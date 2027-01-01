"""Durable text-publication evidence in the existing per-target checkpoint table.

No response/transport flag alone permits a resend. The checkpoint is committed
before entering a publisher; a lost acknowledgement requires reconciliation.
Approved video publications keep their existing independent state machine.
"""
from dataclasses import asdict
from datetime import UTC, datetime
import json

from sqlalchemy import select

from postbridge.domain.errors import ValidationError
from postbridge.domain.models import TelegramAlbumReceipt
from postbridge.models.domain import PublicationTargetOrm, VideoDeliveryStateOrm
from postbridge.models.domain import ChannelOrm
from postbridge.integrations.platform_policy import assert_channel_enabled, disabled_platforms

TEXT_DELIVERY_KIND = "text_publication_v1"
SAFE_OUTCOMES = {"not_sent", "rejected"}
UNKNOWN_CODE = "PUBLICATION_DELIVERY_UNKNOWN"
UNKNOWN_MESSAGE = "Delivery acknowledgement is unknown; reconcile the destination before resending"


def text_delivery_state(session, target_id):
    row = session.scalar(select(VideoDeliveryStateOrm).where(VideoDeliveryStateOrm.target_id == target_id)
                         .execution_options(populate_existing=True))
    if row is None:
        return {}
    try:
        # Tagged text receipts contain no credentials, payload or provider URLs.
        # The existing video writer continues to own encrypted video checkpoints.
        state = json.loads(row.encrypted_state)
        if isinstance(state, dict) and state.get("kind") == TEXT_DELIVERY_KIND:
            return state
    except (ValueError, TypeError):
        pass
    # A legacy, unreadable or different receipt is never proof of non-delivery.
    return {"outcome": "unknown"}


def write_text_delivery(
    session, target_id, outcome, *, attempt_id, error_code=None, telegram_album: TelegramAlbumReceipt | None = None,
    provider_trace_id: str | None = None,
):
    row = session.get(VideoDeliveryStateOrm, target_id)
    if row is None:
        row = VideoDeliveryStateOrm(target_id=target_id)
        session.add(row)
    state = {"kind": TEXT_DELIVERY_KIND, "attempt_id": attempt_id, "outcome": outcome}
    if error_code:
        state["error_code"] = error_code
    if outcome == "not_sent" and error_code == "EXTERNAL_API_INSTAGRAM_MEDIA_PREPARE_ERROR" and provider_trace_id:
        state["provider_trace_id"] = provider_trace_id
    if telegram_album is not None:
        state["telegram_album"] = asdict(telegram_album)
    row.encrypted_state = json.dumps(state, sort_keys=True)
    row.updated_at = datetime.now(UTC)
    session.flush()


def delivery_view(session, target):
    if target.status == "unknown":
        outcome = "unknown"
    elif target.status == "published" and target.external_post_id:
        outcome = "sent"
    else:
        state = text_delivery_state(session, target.id)
        outcome = state.get("outcome")
        if outcome and outcome not in SAFE_OUTCOMES:
            outcome = "unknown"
        if not outcome:
            outcome = "not_started" if target.status == "pending" and not target.retry_count else "unknown"
    return {"delivery_outcome": outcome,
            "reconciliation_required": outcome == "unknown",
            "delivery_retry_safe": outcome in SAFE_OUTCOMES}


def retry_is_proven_safe(session, target):
    return text_delivery_state(session, target.id).get("outcome") in SAFE_OUTCOMES


def begin_text_dispatch(session, target_id, attempt_id, *, prepared_media: tuple[str, str] | None = None, authorize=None):
    if prepared_media is not None:
        from postbridge.services.publication_media_lifecycle import lock_publication_media_scope, start_provider_media_lease

        tenant_id, asset_id = prepared_media
        lock_publication_media_scope(session, tenant_id)
    target = session.scalar(select(PublicationTargetOrm).where(PublicationTargetOrm.id == target_id)
                            .with_for_update().execution_options(populate_existing=True))
    state = text_delivery_state(session, target_id)
    if (target is None or target.status != "publishing" or state.get("attempt_id") != attempt_id
            or state.get("outcome") != "not_sent"):
        session.rollback()
        raise ValidationError(code="VALIDATION_PUBLICATION_CLAIM_LOST",
                              message="Publication claim changed before dispatch", details={"target_id": target_id})
    if authorize is not None:
        try:
            authorize(session, target)
        except Exception:
            session.rollback()
            raise
    if prepared_media is not None:
        if target.tenant_id != tenant_id:
            session.rollback()
            raise ValidationError(code="VALIDATION_PUBLICATION_CLAIM_LOST", message="Publication scope changed")
        start_provider_media_lease(session, tenant_id=tenant_id, target_id=target_id,
                                   attempt_id=attempt_id, asset_id=asset_id)
    write_text_delivery(session, target_id, "dispatching", attempt_id=attempt_id)
    session.commit()


def checkpoint_provider_acceptance(session, target_id, attempt_id, external_id):
    target = session.scalar(select(PublicationTargetOrm).where(PublicationTargetOrm.id == target_id)
                            .with_for_update().execution_options(populate_existing=True))
    state = text_delivery_state(session, target_id)
    if (target is None or target.status != "publishing" or state.get("attempt_id") != attempt_id
            or state.get("outcome") != "dispatching"):
        session.rollback()
        raise ValidationError(code="VALIDATION_PUBLICATION_CLAIM_LOST",
                              message="Publication claim changed while recording provider acceptance")
    target.external_post_id = external_id
    target.updated_at = datetime.now(UTC)
    session.commit()


def text_failure_outcome(error):
    # These explicit adapter assertions must describe the final publish boundary,
    # not a transport retry hint or an intermediate media-upload response.
    outcome = error.details.get("publication_outcome")
    if outcome in SAFE_OUTCOMES:
        return outcome
    return "unknown"


def mark_text_failure(
    session, target_id, attempt_id, error, *, outcome, correlation_id=None, manages_prepared_media=False,
):
    from postbridge.observability.failure_class import classify_publication_failure
    from postbridge.observability.metrics import inc_publication_failure
    from postbridge.storage.publication_status_event_outbox import enqueue_publication_target_status_changed
    session.rollback()
    target = session.scalar(select(PublicationTargetOrm).where(PublicationTargetOrm.id == target_id)
                            .with_for_update().execution_options(populate_existing=True))
    if target is None or text_delivery_state(session, target_id).get("attempt_id") != attempt_id:
        session.rollback()
        return
    write_text_delivery(
        session, target_id, outcome, attempt_id=attempt_id, error_code=error.code,
        provider_trace_id=error.details.get("provider_trace_id"),
    )
    if manages_prepared_media:
        from postbridge.services.publication_media_lifecycle import finish_publication_media

        finish_publication_media(session, target_id, attempt_id,
                                 terminal=error.details.get("provider_media_terminal"))
    inc_publication_failure(classify_publication_failure(error))
    target.status = "failed" if outcome in SAFE_OUTCOMES else "unknown"
    target.error_code = error.code if outcome in SAFE_OUTCOMES else UNKNOWN_CODE
    target.error_message = (error.message or "")[:2048] if outcome in SAFE_OUTCOMES else UNKNOWN_MESSAGE
    target.updated_at = datetime.now(UTC)
    enqueue_publication_target_status_changed(session, target, correlation_id=correlation_id)
    session.commit()


def prepare_manual_dispatch(session, target, *, correlation_id=None):
    """Retry only durable, proven refusals; keep approved video dispatch unchanged."""
    if not (target.status == "published" and target.external_post_id) and disabled_platforms():
        channel = session.get(ChannelOrm, target.channel_id)
        assert_channel_enabled(channel, tenant_id=target.tenant_id, requested_platform=target.platform)
    from postbridge.services.video_publication import approval_for_plan
    if approval_for_plan(session, target.publication_plan_id):
        return
    from postbridge.storage.publication_status_event_outbox import enqueue_publication_target_status_changed
    target = session.scalar(select(PublicationTargetOrm).where(PublicationTargetOrm.id == target.id)
                            .with_for_update().execution_options(populate_existing=True))
    if target is None:
        session.rollback()
        raise ValidationError(code="VALIDATION_PUBLICATION_TARGET_NOT_FOUND", message="Publication target not found")
    state = text_delivery_state(session, target.id)
    first_dispatch = target.status == "pending" and not target.retry_count and not state
    if target.status == "published" and target.external_post_id:
        session.rollback()
        return
    if not first_dispatch and not (target.status in {"failed", "pending"} and retry_is_proven_safe(session, target)):
        session.rollback()
        raise ValidationError(code="VALIDATION_PUBLICATION_RECONCILIATION_REQUIRED", message=UNKNOWN_MESSAGE,
                              details={"target_id": target.id, "delivery_outcome": "unknown", "reconciliation_required": True})
    if target.status == "failed":
        _assert_buffered_editorial_retry(session, target)
        target.status, target.error_code, target.error_message = "pending", None, None
        target.retry_count += 1
        target.updated_at = datetime.now(UTC)
        enqueue_publication_target_status_changed(session, target, correlation_id=correlation_id)
    session.commit()


def _assert_buffered_editorial_retry(session, target):
    from postbridge.models.domain import AgentTaskOrm, ContentItemOrm, PublicationPlanOrm
    from postbridge.services.postbridge_workspace_content import _load_extra

    plan = session.get(PublicationPlanOrm, target.publication_plan_id)
    if not plan or plan.strategy != "editorial_media":
        return
    content = session.get(ContentItemOrm, plan.content_item_id)
    snapshot = _load_extra(content.body_structured_json).get("editorial_media", {}) if content else {}
    release_id = snapshot.get("ready_release_id")
    if not release_id:
        return
    from postbridge.models.ready_release import ReadyReleaseOrm
    from postbridge.services.ready_release_buffer import permits_editorial_delivery

    release = session.get(ReadyReleaseOrm, release_id, populate_existing=True)
    if release and (release.issue or {}).get("policy_dispatch_attempt"):
        raise ValidationError(code="VALIDATION_PUBLICATION_RECONCILIATION_REQUIRED",
                              message="The approved occurrence is already bound to a publication attempt",
                              details={"target_id": target.id})
    task = session.get(AgentTaskOrm, snapshot.get("task_id"))
    if (target.retry_count or target.external_post_id or not task or task.tenant_id != target.tenant_id
            or task.status != "active"
            or not permits_editorial_delivery(session, task, release_id=release_id, content_id=content.id,
                target_id=target.channel_id, slot=snapshot.get("scheduled_for"), now=datetime.now(UTC))):
        raise ValidationError(code="VALIDATION_PUBLICATION_RECONCILIATION_REQUIRED",
                              message="The assigned editorial target cannot be retried",
                              details={"target_id": target.id})
