"""Use an assigned video release through the existing approval transaction."""

from datetime import UTC, datetime, timedelta

from postbridge.config import get_settings
from postbridge.domain.errors import PostbridgeError
from postbridge.models.domain import AgentRunOrm, VideoAgentExecutionOrm
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.services import ready_release_buffer as buffer
from postbridge.services.video_auto_publication import assert_policy
from postbridge.services.video_publication import ApproveVideoPublication, approve_publication, fingerprint


def _read_video_claim(db, tenant_id, task_id, release_id, *, now, lock):
    from postbridge.services.video_schedules import utc

    task = buffer._task(db, tenant_id, task_id, lock=lock)
    item = db.get(ReadyReleaseOrm, release_id, populate_existing=True)
    if not item or item.task_id != task.id or item.status != "claimed" or not item.issue.get("binding"):
        raise buffer._error("NOT_FOUND", "Video claim not found")
    binding = item.issue["binding"]
    deliverable = binding["deliverable"]
    if deliverable["kind"] != "video":
        raise buffer._error("NOT_FOUND", "Video claim not found")
    stamp, deadline = utc(item.slot_at), utc(item.slot_deadline)
    claim_hash = fingerprint([tenant_id, task_id, release_id, item.policy_hash, stamp.isoformat(),
                              deadline.isoformat(), binding])
    receipt = item.issue.get("delivery_approvals")
    if receipt is None:
        row = buffer._buffer(db, task)
        if not row or task.status != "active" or item.policy_hash != buffer._policy(task, row):
            raise buffer._error("POLICY_CHANGED", "Approval for this scheduled release was revoked")
        if now >= deadline:
            raise buffer._error("DEADLINE_MISSED", "The video claim has expired")
    return item, {
        "tenant_id": tenant_id, "task_id": task_id, "release_id": release_id, "claim_hash": claim_hash,
        "actor_user_id": binding["actor_user_id"], "slot_at": stamp.isoformat(), "deadline_at": deadline.isoformat(),
        "run_id": deliverable["run_id"], "outputs": deliverable["outputs"],
        "state": "approved" if receipt is not None else "pending", "approvals": receipt,
    }


def read_video_claim(db, tenant_id, task_id, release_id, *, now=None):
    return _read_video_claim(db, tenant_id, task_id, release_id, now=now or datetime.now(UTC), lock=False)[1]


def approve_video_claim(db, tenant_id, task_id, release_id, claim_hash, *, now=None):
    from postbridge.services.ready_release_checks import inspect_existing_issue

    now = now or datetime.now(UTC)
    item, value = _read_video_claim(db, tenant_id, task_id, release_id, now=now, lock=True)
    if value["claim_hash"] != claim_hash:
        raise buffer._error("CLAIM_CHANGED", "Approval does not match the fixed video set")
    if value["state"] == "approved":
        return value
    with db.begin_nested():
        task = buffer._task(db, tenant_id, task_id, lock=False)
        execution = db.get(VideoAgentExecutionOrm, value["run_id"])
        assert_policy(db, tenant_id, execution)
        snapshot = inspect_existing_issue(db, task, item.issue["production_receipt"], item.material)
        if fingerprint(snapshot) != item.issue["hash"]:
            raise buffer._error("CLAIM_CHANGED", "Video outputs no longer match their prepared versions")
        approvals = []
        for output in value["outputs"]:
            approved = approve_publication(db, tenant_id, output["content_item_id"],
                ApproveVideoPublication.model_validate(output["approval"]), schedule_run_id=execution.id,
                commit=False, buffer_release_id=release_id)
            approvals.append({"content_item_id": output["content_item_id"], "approval_id": approved["approval_id"]})
        db.get(AgentRunOrm, execution.id).status = "completed"
        item.issue = {**item.issue, "delivery_approvals": approvals}
    return {**value, "state": "approved", "approvals": approvals}


def use_due_video_buffer(session, task, config, *, now):
    """Advance the existing schedule and approve only the selected prepared release."""
    from postbridge.services.video_schedules import next_production_at, utc

    due = utc(task.next_run_at)
    task.last_run_at = now
    task.next_run_at = next_production_at(task.schedule_cron, task.timezone, config, base=now)
    settings = get_settings()
    if not config.production_lead_minutes:
        buffer.record_shortage(session, task.tenant_id, task.id, "READY_BUFFER_VIDEO_CONSENT_REQUIRED", stage="approval", now=now)
        return None
    publish_at = due + timedelta(minutes=config.production_lead_minutes)
    slot = buffer.ReleaseSlot(opens_at=due, slot_at=publish_at, deadline_at=publish_at)
    from postbridge.services.ready_release_outcomes import record_slot

    if settings.postbridge_app_mode == "saas" and not (settings.saas_base_url and settings.status_event_webhook_token):
        code = "READY_BUFFER_HOSTED_VIDEO_ADMISSION_REQUIRED"
    elif not config.auto_publication:
        code = "READY_BUFFER_VIDEO_CONSENT_REQUIRED"
    else:
        code = None
    if code:
        buffer.record_shortage(session, task.tenant_id, task.id, code, stage="approval", now=now)
        record_slot(session, task, slot, {"code": code}, now=now)
        return None
    try:
        # Either all language approvals are accepted with this claim or the whole operation rolls back.
        with session.begin_nested():
            result = buffer.claim(session, task.tenant_id, task.id, slot, now=now)
            record_slot(session, task, slot, result, now=now)
            if result["state"] != "claimed":
                if result.get("code"):
                    buffer.record_shortage(session, task.tenant_id, task.id, result["code"], stage="approval", now=now)
                return None
            if settings.postbridge_app_mode == "saas":
                # The committed claim is dispatched to SaaS before any target gets approved.
                return None
            value = read_video_claim(session, task.tenant_id, task.id, result["release_id"], now=now)
            approve_video_claim(session, task.tenant_id, task.id, result["release_id"], value["claim_hash"], now=now)
            return session.get(AgentRunOrm, value["run_id"])
    except PostbridgeError as exc:
        buffer.record_shortage(session, task.tenant_id, task.id, exc.code, stage="approval", now=now)
        record_slot(session, task, slot, {"code": exc.code}, now=now)
        return None
