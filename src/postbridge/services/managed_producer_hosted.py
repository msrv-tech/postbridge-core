"""Hosted machine preparation and fresh admission of an exactly reviewed output."""

from datetime import UTC, datetime

import httpx

from postbridge.config import get_settings
from postbridge.domain.errors import PostbridgeError
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.services import managed_editorial_output, ready_release_buffer as buffer
from postbridge.services.prepared_editorial_stock import occurrence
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


def prepare_in_window(session_factory, tenant_id, task_id):
    now = datetime.now(UTC)
    from postbridge.services import managed_output_policy as policy_runtime

    with session_factory() as db:
        try:
            task = buffer._task(db, tenant_id, task_id, lock=False)
            row, managed = managed_editorial_output._current(db, task)
            if managed.policy:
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
    from pydantic import ValidationError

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
