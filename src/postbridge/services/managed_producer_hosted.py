"""Hosted machine preparation and fresh admission of an exactly reviewed output."""

from datetime import UTC, datetime

import httpx
from pydantic import ValidationError

from postbridge.config import get_settings
from postbridge.domain.errors import PostbridgeError
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.services import managed_editorial_output, managed_photo_ingress as photo, managed_recurring_input as recurring
from postbridge.services import ready_release_buffer as buffer
from postbridge.services.prepared_editorial_stock import occurrence
from postbridge.services.video_publication import fingerprint
from postbridge.services.video_schedules import utc

_ROOT = "/internal/agent/managed-output"


def _post(path, payload, *, timeout):
    settings = get_settings()
    if settings.postbridge_app_mode != "saas" or not settings.saas_base_url or not settings.status_event_webhook_token:
        return None
    try:
        with httpx.Client(timeout=timeout) as client:
            response = client.post(settings.saas_base_url.rstrip("/") + _ROOT + path, json=payload,
                                   headers={"X-Core-Event-Token": settings.status_event_webhook_token})
        body = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None
    return body if isinstance(body, dict) else None


_INPUT_SHORTAGES = {
    "pending": "READY_BUFFER_PRODUCTION_PENDING",
    "unknown": "READY_BUFFER_RECURRING_INPUT_UNKNOWN",
    "empty": "READY_BUFFER_RECURRING_INPUT_EMPTY",
    "revoked": "READY_BUFFER_CONSENT_REQUIRED",
    "expired": "READY_BUFFER_DEADLINE_MISSED",
    "rejected": "READY_BUFFER_MATERIALS_CHANGED",
}


def _prepare_photo_source(session_factory, claim):
    """Complete private intake before sending the existing recurring MCP request."""
    with session_factory() as db:
        request = photo.start_offer(db, claim, now=datetime.now(UTC))
        db.commit()
    ack = None
    if request is not None:
        path = "/producer-photo-ingresses"
        payload = photo.document(request)
        if request.op == "offer":
            _post(path, payload, timeout=8)
        raw = _post(path, {**payload, "op": "read"}, timeout=6)
        try:
            result = photo.PhotoIngressResult.model_validate(raw)
        except ValidationError:
            return None
        if result.state != "acknowledged":
            return None
        ack = result.ack
    with session_factory() as db:
        first = photo.start_source(db, claim, ack, now=datetime.now(UTC))
        db.commit()
    return first


def _prepare_recurring(session_factory, tenant_id, task_id, claim, *, first):
    from postbridge.services import managed_output_policy as policy_runtime

    result = _post("/producer-inputs", {
        "tenant_id": tenant_id, "task_id": task_id, "claim_id": str(claim.claim_id),
        "claim_sha256": fingerprint(recurring._json(claim)), "op": "ensure" if first else "read",
    }, timeout=25 if first else 10)
    try:
        outcome = recurring.InputResult.model_validate(result)
    except ValidationError:
        outcome = recurring.InputResult(state="unknown")

    with session_factory() as db:
        try:
            now = datetime.now(UTC)
            if not outcome.receipt:
                _, slot, _, _, _, _ = policy_runtime._preparation_scope(db, tenant_id, task_id, now=now)
                state = slot.issue.get(recurring.STATE) or {}
                if state.get("claim") == recurring._json(claim) and not state.get("receipt"):
                    buffer.record_shortage(db, tenant_id, task_id, _INPUT_SHORTAGES[outcome.state],
                                           stage="production", now=now)
                    db.commit()
                return None
            recurring.accept_verified_receipt(db, tenant_id, task_id, outcome.receipt, now=now)
            request = policy_runtime.pin_preparation(db, tenant_id, task_id, now=now)
            db.commit()
        except PostbridgeError:
            return None
    return request


def prepare_in_window(session_factory, tenant_id, task_id):
    now = datetime.now(UTC)
    from postbridge.services import managed_output_policy as policy_runtime

    claim = None
    with session_factory() as db:
        try:
            task = buffer._task(db, tenant_id, task_id, lock=False)
            row, managed = managed_editorial_output._current(db, task)
            if managed.policy:
                if managed.policy.recurring_input_source:
                    claim, first = recurring.claim_preparation(db, tenant_id, task_id, now=now)
                    release_id = str(claim.release_id)
                else:
                    request = policy_runtime.pin_preparation(db, tenant_id, task_id, now=now)
                    _, release_id = occurrence(db, tenant_id, task_id, utc(task.next_run_at).isoformat())
                db.commit()
                expected_decision = policy_runtime.DECISION
            else:
                context = managed_editorial_output.producer_context(db, tenant_id, task_id, now=now)
                approval = context["producer"].get("standing_approval")
                if not approval or datetime.fromisoformat(approval["scheduled_for"]) != datetime.fromisoformat(context["scheduled_for"]):
                    return
                _, release_id = occurrence(db, tenant_id, task_id, context["scheduled_for"])
                slot = db.get(ReadyReleaseOrm, release_id)
                if (not slot or slot.policy_hash != context["policy_hash"] or slot.status not in {"preparing", "ready"}
                        or (slot.material.get(managed_editorial_output.KEY)
                            and not slot.issue["production_receipt"].get("producer_artifact_sha256"))):
                    return
                request = {key: context[key] for key in ("tenant_id", "task_id", "scheduled_for", "policy_hash")}
                request["purpose"] = "scheduled"
                expected_decision = "standing_approved"
        except PostbridgeError:
            return

    if claim is not None:
        if claim.source.photo_ingress_scope_sha256:
            try:
                first = _prepare_photo_source(session_factory, claim)
            except PostbridgeError:
                return
            if first is None:
                return
        request = _prepare_recurring(session_factory, tenant_id, task_id, claim, first=first)
        if request is None:
            return
    receipt = _post("/producer-preparations", request, timeout=35)
    now = datetime.now(UTC)
    if not receipt or (receipt.get("state"), receipt.get("decision"), receipt.get("release_id"),
                       receipt.get("run_id")) != ("ready", expected_decision, release_id, release_id):
        return
    with session_factory() as db:
        # The ordinary refill poll remains active until this acknowledgement is durable.
        try:
            task = buffer._task(db, tenant_id, task_id, lock=True)
            row, _ = managed_editorial_output._current(db, task)
        except PostbridgeError:
            return
        slot = db.get(ReadyReleaseOrm, release_id, populate_existing=True)
        due = datetime.fromisoformat(request["scheduled_for"])
        if (utc(task.next_run_at) != due or now >= due or buffer._policy(task, row) != request["policy_hash"]
                or not slot or slot.status != "ready" or slot.policy_hash != request["policy_hash"]
                or slot.issue.get("decision") != expected_decision):
            return
        if expected_decision == policy_runtime.DECISION:
            saved = slot.issue["production_receipt"]
            proof = saved["policy_preparation"]
            if any(receipt.get(key) != proof[key] for key in ("proof_id", "proof_sha256")) or (
                    receipt.get("content_item_id") != saved["content_item_id"]):
                return
        slot.issue = {**slot.issue, "producer_acknowledged": True}
        row.next_refill_at = due
        db.commit()


def authorize_delivery(task, item, snapshot):
    result = _post("/producer-admission", {"purpose": "scheduled", "tenant_id": task.tenant_id,
        "task_id": task.id, "bridge_id": snapshot["bridge_id"], "scheduled_for": item.material["scheduled_for"],
        "policy_hash": item.policy_hash, "release_id": item.id}, timeout=4)
    if result != {"approved": True, "release_id": item.id, "policy_hash": item.policy_hash}:
        raise buffer._error("CONSENT_REQUIRED", "The managed producer or approved output is no longer authorized")


def authorize_policy_slot(task, item, snapshot):
    from postbridge.services.managed_output_policy import admission_request
    from postbridge.services.managed_policy_contract import SlotAdmission

    request = admission_request(task, item, snapshot)
    result = _post("/producer-admission", request.model_dump(mode="json", exclude_none=True), timeout=4)
    try:
        receipt = SlotAdmission.model_validate(result)
    except ValidationError:
        raise buffer._error("CONSENT_REQUIRED", "The managed output is unavailable for this slot") from None
    if receipt.model_dump(mode="json", exclude={"approved"}, exclude_none=True) != request.model_dump(
            mode="json", exclude_none=True):
        raise buffer._error("CONSENT_REQUIRED", "The managed output slot admission does not match")
