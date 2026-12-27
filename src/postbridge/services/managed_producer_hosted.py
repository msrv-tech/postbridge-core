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
    with session_factory() as db:
        try:
            context = managed_editorial_output.producer_context(db, tenant_id, task_id, now=now)
        except PostbridgeError:
            return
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
    receipt = _post("/producer-preparations", {**request, "purpose": "scheduled"}, timeout=35)
    now = datetime.now(UTC)
    if not receipt or (receipt.get("state"), receipt.get("decision"), receipt.get("release_id"),
                       receipt.get("run_id")) != ("ready", "standing_approved", release_id, release_id):
        return
    with session_factory() as db:
        # The ordinary refill poll remains active until this acknowledgement is durable.
        try:
            task = buffer._task(db, tenant_id, task_id, lock=True)
            row, _ = managed_editorial_output._current(db, task)
        except PostbridgeError:
            return
        slot = db.get(ReadyReleaseOrm, release_id, populate_existing=True)
        due = datetime.fromisoformat(context["scheduled_for"])
        if (utc(task.next_run_at) != due or now >= due or buffer._policy(task, row) != context["policy_hash"]
                or not slot or slot.status != "ready" or slot.policy_hash != context["policy_hash"]
                or slot.issue.get("decision") != "standing_approved"):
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
