"""Beat-driven replenishment and post-commit hosted video admission."""

from datetime import UTC, datetime, timedelta
import re

import httpx
from sqlalchemy import or_, select

from postbridge.config import get_settings
from postbridge.db import SESSION_LOCAL
from postbridge.domain.errors import PostbridgeError
from postbridge.models.domain import AgentTaskOrm
from postbridge.models.ready_release import ReadyReleaseBufferOrm, ReadyReleaseOrm, ReadyReleaseOutcomeOrm
from postbridge.services import ready_release_buffer as buffer
from postbridge.services.material_mcp_context import dispatch_ticket, has_mcp_refill
from postbridge.services.ready_release_handoff import read_video_claim
from postbridge.services.ready_release_outcomes import notice_payload, observe, record_admission_failure
from postbridge.services.ready_release_refill import prepare_finished_drafts, run_cycle
from postbridge.services.video_schedules import utc
from postbridge.workers.celery_app import celery_app


@celery_app.task(name="postbridge.ready_buffer.refill", soft_time_limit=120, time_limit=150)
def refill_ready_buffer(task_id, tenant_id, refill_ticket_id=None):
    if refill_ticket_id is None:
        with SESSION_LOCAL() as db:
            row = db.get(ReadyReleaseBufferOrm, task_id)
            if has_mcp_refill(row):
                return
            prepare_finished_drafts(db, task_id, tenant_id)
    with SESSION_LOCAL() as db:
        if refill_ticket_id is None:
            preparation_id = run_cycle(db, task_id, tenant_id)
        else:
            run_cycle(db, task_id, tenant_id, refill_ticket_id=refill_ticket_id)
            return
    if preparation_id:
        from postbridge.workers.tasks import run_agent_task_task

        run_agent_task_task.delay(task_id, tenant_id, preparation_id=preparation_id)
    elif refill_ticket_id is None:
        from postbridge.services.managed_producer_hosted import prepare_in_window

        prepare_in_window(SESSION_LOCAL, tenant_id, task_id)


@celery_app.task(name="postbridge.ready_buffer.request_admission", soft_time_limit=40, time_limit=50)
def request_ready_admission(task_id, tenant_id, release_id):
    settings = get_settings()
    if settings.postbridge_app_mode != "saas" or not settings.saas_base_url or not settings.status_event_webhook_token:
        return
    with SESSION_LOCAL() as db:
        item = db.scalar(select(ReadyReleaseOrm).join(ReadyReleaseBufferOrm,
            ReadyReleaseBufferOrm.task_id == ReadyReleaseOrm.task_id).where(
            ReadyReleaseOrm.id == release_id, ReadyReleaseOrm.task_id == task_id,
            ReadyReleaseBufferOrm.tenant_id == tenant_id).with_for_update(of=ReadyReleaseOrm, skip_locked=True))
        now = datetime.now(UTC)
        if not item or not item.next_admission_at or utc(item.next_admission_at) > now:
            return
        # Reserve a callback attempt before network I/O. Preserve pending receipts after
        # the deadline until SaaS confirms the original hold or its exact release.
        delay = 60 if now < utc(item.slot_deadline) else 600
        item.next_admission_at = now + timedelta(seconds=delay)
        db.commit()
    try:
        with httpx.Client(timeout=30) as client:
            response = client.post(f"{settings.saas_base_url.rstrip('/')}/internal/video/ready-buffer-claim",
                headers={"X-Core-Event-Token": settings.status_event_webhook_token},
                json={"tenant_id": tenant_id, "task_id": task_id, "release_id": release_id})
    except httpx.HTTPError:
        # The next dispatch reads the same durable claim. An unknown response never makes a second slot.
        return
    if response.status_code == 200:
        try:
            receipt = response.json()
        except ValueError:
            return
        if not isinstance(receipt, dict) or receipt.get("release_id") != release_id:
            return
        with SESSION_LOCAL() as db:
            item = db.scalar(select(ReadyReleaseOrm).where(ReadyReleaseOrm.id == release_id).with_for_update())
            if not item or not item.next_admission_at:
                return
            try:
                authoritative = read_video_claim(db, tenant_id, task_id, release_id)["state"]
            except PostbridgeError as exc:
                authoritative = {
                    "READY_BUFFER_DEADLINE_MISSED": "expired",
                    "READY_BUFFER_POLICY_CHANGED": "revoked",
                }.get(exc.code)
            if authoritative in {"approved", "expired", "revoked"} and receipt.get("state") == authoritative:
                item.issue = {**item.issue, "saas_admission_receipt": {"state": authoritative, "release_id": release_id}}
                item.next_admission_at = None
                db.commit()
        return
    if response.status_code in {402, 403, 409, 422}:
        try:
            code = response.json().get("code")
        except (ValueError, AttributeError):
            code = None
        if not isinstance(code, str) or not re.fullmatch(r"[A-Z0-9_]{1,128}", code):
            code = "READY_BUFFER_ADMISSION_REJECTED"
        with SESSION_LOCAL() as db:
            try:
                claim = read_video_claim(db, tenant_id, task_id, release_id)
            except PostbridgeError:
                return
            if claim["state"] == "pending":
                buffer.record_shortage(db, tenant_id, task_id, code,
                                       stage="approval", now=datetime.now(UTC))
                record_admission_failure(db, release_id, code)
                db.commit()


@celery_app.task(name="postbridge.ready_buffer.dispatch")
def dispatch_ready_buffers():
    now = datetime.now(UTC)
    with SESSION_LOCAL() as db:
        schedules = db.execute(select(ReadyReleaseBufferOrm.task_id, ReadyReleaseBufferOrm.tenant_id)
            .join(AgentTaskOrm, AgentTaskOrm.id == ReadyReleaseBufferOrm.task_id)
            .where(ReadyReleaseBufferOrm.active.is_(True), AgentTaskOrm.status == "active",
                   AgentTaskOrm.next_run_at.is_not(None),
                   or_(ReadyReleaseBufferOrm.next_refill_at.is_(None), ReadyReleaseBufferOrm.next_refill_at <= now))
            .order_by(ReadyReleaseBufferOrm.next_refill_at.asc().nulls_first(), ReadyReleaseBufferOrm.task_id)
            .limit(25)).all()
        scheduled = []
        for task_id, tenant_id in schedules:
            delivery = dispatch_ticket(db, tenant_id, task_id, now)
            if delivery:
                scheduled.append(delivery)
        db.commit()
        claims = []
        if get_settings().postbridge_app_mode == "saas":
            claims = db.execute(select(ReadyReleaseOrm.task_id, ReadyReleaseBufferOrm.tenant_id, ReadyReleaseOrm.id)
                .join(ReadyReleaseBufferOrm, ReadyReleaseBufferOrm.task_id == ReadyReleaseOrm.task_id)
                .where(ReadyReleaseOrm.status == "claimed", ReadyReleaseOrm.next_admission_at <= now)
                .order_by(ReadyReleaseOrm.next_admission_at, ReadyReleaseOrm.id).limit(25)).all()
        outcomes = db.scalars(select(ReadyReleaseOutcomeOrm.id).where(ReadyReleaseOutcomeOrm.next_check_at <= now)
            .order_by(ReadyReleaseOutcomeOrm.next_check_at, ReadyReleaseOutcomeOrm.id).limit(25)).all()
    for outcome_id in outcomes:
        process_ready_outcome.delay(outcome_id)
    for task_id, tenant_id, release_id in claims:
        request_ready_admission.delay(task_id, tenant_id, release_id)
    for delivery in scheduled:
        refill_ready_buffer.delay(*delivery)
    return len(scheduled) + len(claims) + len(outcomes)


@celery_app.task(name="postbridge.ready_buffer.process_outcome", soft_time_limit=40, time_limit=50)
def process_ready_outcome(outcome_id):
    settings = get_settings()
    hosted = settings.postbridge_app_mode == "saas"
    now = datetime.now(UTC)
    with SESSION_LOCAL() as db:
        task_id = db.scalar(select(ReadyReleaseOutcomeOrm.task_id).where(
            ReadyReleaseOutcomeOrm.id == outcome_id, ReadyReleaseOutcomeOrm.next_check_at <= now))
        # Match the schedule/approval transaction's lock order before deciding the slot.
        if not task_id or not db.scalar(select(AgentTaskOrm.id).where(AgentTaskOrm.id == task_id)
                                       .with_for_update(skip_locked=True)):
            return
        row = db.scalar(select(ReadyReleaseOutcomeOrm).where(
            ReadyReleaseOutcomeOrm.id == outcome_id, ReadyReleaseOutcomeOrm.next_check_at <= now
        ).with_for_update(skip_locked=True))
        if not row:
            return
        observe(db, row, now=now, hosted=hosted)
        payload = None
        if row.notice_state == "pending":
            # Callback retries deduplicate in the durable SaaS outbox. They never resend SMTP.
            row.next_check_at = now + timedelta(minutes=1)
            if hosted and settings.saas_base_url and settings.status_event_webhook_token:
                payload = notice_payload(row)
        db.commit()
    if payload is None:
        return
    try:
        with httpx.Client(timeout=30) as client:
            response = client.post(f"{settings.saas_base_url.rstrip('/')}/internal/agent/ready-buffer-outcomes/{outcome_id}",
                headers={"X-Core-Event-Token": settings.status_event_webhook_token}, json=payload)
        if response.status_code != 200:
            return
        receipt = response.json()
    except (httpx.HTTPError, ValueError):
        return
    if (not isinstance(receipt, dict) or receipt.get("outcome_id") != outcome_id
            or receipt.get("state") not in {"queued", "recipient_unavailable"}):
        return
    with SESSION_LOCAL() as db:
        row = db.scalar(select(ReadyReleaseOutcomeOrm).where(ReadyReleaseOutcomeOrm.id == outcome_id
            ).with_for_update())
        if row and row.notice_state == "pending":
            row.notice_state, row.next_check_at = receipt["state"], None
            db.commit()
