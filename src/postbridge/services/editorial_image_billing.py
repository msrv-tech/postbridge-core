"""Hosted admission and settlement for editorial media jobs."""

import httpx
from sqlalchemy import select

from postbridge.config import get_settings
from postbridge.domain.errors import ValidationError
from postbridge.models.domain import AgentRunOrm, ContentCandidateOrm

ORIGIN_KEY = "_origin"
ORIGIN = "editorial_schedule"
INTERACTIVE_ORIGIN = "workspace_interactive"
PLATFORM_IMAGE_POLICY = "_platform_image_policy"


def is_scheduled_editorial_job(session, job) -> bool:
    if (job.request_payload or {}).get(ORIGIN_KEY) == ORIGIN:
        return True
    prefix, _, candidate_id = (job.correlation_id or "").partition(":")
    if prefix != "agent-candidate" or not candidate_id or not job.content_item_id:
        return False
    # Older pending jobs do not carry the origin. Check their saved candidate
    # and run, since the incoming editor correlation header is caller supplied.
    return session.scalar(select(AgentRunOrm.trigger_type).join(
        ContentCandidateOrm, ContentCandidateOrm.agent_run_id == AgentRunOrm.id,
    ).where(
        ContentCandidateOrm.id == candidate_id, ContentCandidateOrm.tenant_id == job.tenant_id,
        ContentCandidateOrm.content_item_id == job.content_item_id, AgentRunOrm.tenant_id == job.tenant_id,
    )) == "scheduled"


def _call(tenant_id: str, job_id: str, *, action: str) -> httpx.Response:
    settings = get_settings()
    if not settings.saas_base_url or not settings.status_event_webhook_token:
        raise ValidationError(
            code="MEDIA_GENERATION_BUDGET_UNAVAILABLE",
            message="Workspace image billing is unavailable",
        )
    with httpx.Client(timeout=10) as client:
        return client.post(
            f"{settings.saas_base_url.rstrip('/')}/internal/agent/media-generation-jobs/{job_id}",
            headers={"X-Core-Event-Token": settings.status_event_webhook_token},
            json={"tenant_id": tenant_id, "action": action},
        )


def _receipt(response: httpx.Response, job_id: str) -> dict:
    if response.status_code != 200:
        return {}
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) and body.get("job_id") == job_id else {}


def authorize(tenant_id: str, job_id: str, requester_user_id: str | None) -> dict:
    if not requester_user_id:
        raise ValidationError(
            code="MEDIA_GENERATION_BUDGET_DENIED",
            message="Image generation needs a current workspace editor",
        )
    try:
        response = _call(tenant_id, job_id, action="authorize")
        receipt = _receipt(response, job_id)
        if receipt.get("authorized") is True:
            return receipt
        if response.status_code in {402, 403, 404, 409}:
            raise ValidationError(
                code="MEDIA_GENERATION_BUDGET_DENIED",
                message="Current workspace access or image budget does not allow generation",
                details={"status_code": response.status_code},
            )
    except httpx.HTTPError:
        pass
    raise ValidationError(
        code="MEDIA_GENERATION_BUDGET_UNAVAILABLE",
        message="Workspace image billing could not be verified",
    )


def settle(job) -> bool:
    try:
        response = _call(job.tenant_id, job.id, action="account")
    except (httpx.HTTPError, ValidationError):
        return False
    receipt = _receipt(response, job.id)
    units = receipt.get("usage_tokens_charged")
    return (
        receipt.get("status") == job.status and "usage_tokens_charged" in receipt
        and type(units) is type(job.usage_tokens_charged) and units == job.usage_tokens_charged
        and receipt.get("idempotency_key") == f"core-media-generation-job:{job.id}"
    )
