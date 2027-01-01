"""
Исполнение publication_target через registry publishers (фаза 2).

Строка канала для publish_post: ключ target_channel в ChannelOrm.config_json (JSON-объект),
иначе используется external_id.
Креды MAX/VK/Telegram: JSON в channel_credentials (Fernet в encrypted_secret / fallback meta_json);
при отсутствии — publishers могут взять креды из env (как в существующих интеграциях).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from postbridge.domain.errors import InternalError, PostbridgeError, ValidationError
from postbridge.domain.models import ManagedPostMedia, PostPayload
from postbridge.infrastructure.media_storage import managed_media_url, managed_s3_media_asset_id, read_bounded_s3_media_object
from postbridge.integrations.base import TargetPublisher
from postbridge.integrations.media_download import media_urls
from postbridge.integrations.platform_policy import assert_channel_enabled, disabled_platforms
from postbridge.integrations.channel_credentials import load_channel_credential_row
from postbridge.integrations.registry import decode_publish_credentials_for_platform, get_publisher
from postbridge.integrations.telegram.photo_validation import is_valid_telegram_photo
from postbridge.services.publication_delivery_state import (
    SAFE_OUTCOMES, UNKNOWN_CODE, UNKNOWN_MESSAGE, begin_text_dispatch, checkpoint_provider_acceptance,
    mark_text_failure, retry_is_proven_safe, text_delivery_state,
    text_failure_outcome, write_text_delivery,
)
from postbridge.observability.failure_class import classify_publication_failure
from postbridge.observability.metrics import inc_publication_failure
from postbridge.storage.publication_status_event_outbox import (
    enqueue_publication_target_status_changed,
)
from postbridge.models.domain import (
    ChannelOrm,
    ContentItemOrm,
    MediaAssetOrm,
    PublicationPlanOrm,
    PublicationTargetOrm,
    RenderVariantOrm,
)

logger = logging.getLogger(__name__)

PUBLICATION_TARGET_PENDING = "pending"
PUBLICATION_TARGET_PUBLISHING = "publishing"
PUBLICATION_TARGET_PUBLISHED = "published"
PUBLICATION_TARGET_FAILED = "failed"

# Telegram applies the lower photo limit when it fetches a URL.
TELEGRAM_PHOTO_URL_MAX_BYTES = 5_000_000
_TELEGRAM_PHOTO_SIGNATURES = {"image/jpeg": b"\xff\xd8\xff", "image/jpg": b"\xff\xd8\xff",
                              "image/png": b"\x89PNG\r\n\x1a\n"}


def _resolve_target_channel_slug(channel: ChannelOrm) -> str:
    import json

    if channel.config_json:
        try:
            cfg = json.loads(channel.config_json)
            if isinstance(cfg, dict):
                slug = cfg.get("target_channel")
                if isinstance(slug, str) and slug.strip():
                    return slug.strip()
        except json.JSONDecodeError:
            pass
    if channel.external_id and channel.external_id.strip():
        return channel.external_id.strip()
    raise ValidationError(
        code="VALIDATION_CHANNEL_NO_TARGET_SLUG",
        message="channel has no target_channel in config_json and no external_id",
        details={"channel_id": channel.id},
    )


def _assert_target_policy(session: Session, target: PublicationTargetOrm) -> None:
    if disabled_platforms():
        channel = session.get(ChannelOrm, target.channel_id)
        assert_channel_enabled(channel, tenant_id=target.tenant_id, requested_platform=target.platform)


def claim_publication_target_pending(
    session: Session,
    target_id: str,
    *,
    correlation_id: str | None = None,
    text_attempt_id: str | None = None,
) -> bool:
    """pending → publishing, commit. True если строка захвачена."""
    now = datetime.now(UTC)
    from postbridge.services.video_publication import approval_for_plan
    target = session.get(PublicationTargetOrm, target_id)
    if target and target.status == PUBLICATION_TARGET_PUBLISHED:
        return False
    if target:
        _assert_target_policy(session, target)
    approval = approval_for_plan(session, target.publication_plan_id) if target else None
    if target and not approval:
        target = session.scalar(select(PublicationTargetOrm).where(PublicationTargetOrm.id == target_id)
                                .with_for_update().execution_options(populate_existing=True))
        if target is None or target.status != PUBLICATION_TARGET_PENDING:
            session.rollback()
            return False
        state = text_delivery_state(session, target_id)
        if (state and state.get("outcome") not in SAFE_OUTCOMES) or (not state and target.retry_count):
            target.status, target.error_code, target.error_message = "unknown", UNKNOWN_CODE, UNKNOWN_MESSAGE
            target.updated_at = now
            enqueue_publication_target_status_changed(session, target, correlation_id=correlation_id)
            session.commit()
            return False
    if approval:
        from postbridge.config import get_settings
        from postbridge.services.video_delivery_time import admit_target, now_utc
        if not get_settings().video_publication_enabled:
            session.rollback()
            return False
        if target.status != "processing" and not admit_target(session, approval):
            return False
        now = now_utc()
    result = session.execute(
        update(PublicationTargetOrm)
        .where(
            PublicationTargetOrm.id == target_id,
            PublicationTargetOrm.status == ("processing" if target and target.status == "processing" and approval else PUBLICATION_TARGET_PENDING),
        )
        .values(status=PUBLICATION_TARGET_PUBLISHING, updated_at=now)
    )
    if result.rowcount != 1:
        session.rollback()
        return False
    target = session.get(PublicationTargetOrm, target_id)
    if target is not None:
        if not approval:
            write_text_delivery(session, target_id, "not_sent", attempt_id=text_attempt_id or uuid4().hex)
        enqueue_publication_target_status_changed(session, target, correlation_id=correlation_id)
    session.commit()
    return True


def mark_publication_target_failed(
    session: Session,
    target_id: str,
    error: PostbridgeError,
    *,
    correlation_id: str | None = None,
) -> None:
    """publishing → failed с полями ошибки."""
    inc_publication_failure(classify_publication_failure(error))
    now = datetime.now(UTC)
    target = session.get(PublicationTargetOrm, target_id)
    if target is None:
        return
    target.status = PUBLICATION_TARGET_FAILED
    target.error_code = error.code
    target.error_message = (error.message or "")[:2048]
    target.updated_at = now
    enqueue_publication_target_status_changed(session, target, correlation_id=correlation_id)
    session.commit()


def schedule_publication_target_retry(
    session: Session,
    target_id: str,
    exc: PostbridgeError,
    max_retries: int,
    *,
    correlation_id: str | None = None,
) -> bool:
    """failed → pending при допустимом retry (как JobStore.schedule_retry)."""
    from postbridge.services.video_publication import approval_for_plan
    candidate = session.scalar(select(PublicationTargetOrm).where(PublicationTargetOrm.id == target_id)
                               .with_for_update().execution_options(populate_existing=True))
    if candidate and approval_for_plan(session, candidate.publication_plan_id):
        return False
    if not exc.retryable:
        return False
    if candidate is None or not retry_is_proven_safe(session, candidate):
        return False
    target = session.get(PublicationTargetOrm, target_id)
    if target is None or target.status != PUBLICATION_TARGET_FAILED:
        return False
    if target.retry_count >= max_retries:
        return False
    now = datetime.now(UTC)
    target.retry_count += 1
    target.status = PUBLICATION_TARGET_PENDING
    target.error_code = None
    target.error_message = None
    target.updated_at = now
    enqueue_publication_target_status_changed(session, target, correlation_id=correlation_id)
    session.commit()
    return True


def recover_stuck_publication_targets(session: Session, *, timeout_seconds: int) -> list[str]:
    """Only a proven pre-dispatch claim may be requeued after a worker stops."""
    cutoff = datetime.now(UTC) - timedelta(seconds=timeout_seconds)
    now = datetime.now(UTC)
    stuck_ids = list(
        session.scalars(
            select(PublicationTargetOrm.id).where(
                PublicationTargetOrm.status == PUBLICATION_TARGET_PUBLISHING,
                PublicationTargetOrm.updated_at < cutoff,
            )
        ).all()
    )
    if not stuck_ids:
        return []
    from postbridge.services.video_publication import approval_for_plan
    recovered = []
    for target_id in stuck_ids:
        target = session.scalar(select(PublicationTargetOrm).where(PublicationTargetOrm.id == target_id)
                                .with_for_update().execution_options(populate_existing=True))
        if target is None:
            continue
        video = approval_for_plan(session, target.publication_plan_id)
        safe = not video and text_delivery_state(session, target_id).get("outcome") == "not_sent"
        values = {"status": PUBLICATION_TARGET_PENDING if safe else "unknown", "updated_at": now}
        if video:
            values.update(error_code="VIDEO_DELIVERY_UNKNOWN",
                error_message="Worker stopped after claiming delivery; check the destination before any resend")
        elif not safe:
            values.update(error_code=UNKNOWN_CODE, error_message=UNKNOWN_MESSAGE)
        changed = session.execute(update(PublicationTargetOrm).where(PublicationTargetOrm.id == target_id,
            PublicationTargetOrm.status == PUBLICATION_TARGET_PUBLISHING, PublicationTargetOrm.updated_at < cutoff)
            .values(**values).execution_options(synchronize_session=False))
        if changed.rowcount != 1:
            continue
        session.refresh(target)
        if not safe:
            enqueue_publication_target_status_changed(session, target,
                correlation_id="video-stuck-recovery" if video else "text-stuck-recovery")
        else:
            recovered.append(target_id)
    session.commit()
    return recovered


def _build_post_payload(
    content_item_id: str,
    render: RenderVariantOrm | None,
    content: ContentItemOrm | None,
) -> PostPayload:
    text = ""
    if render:
        text = (render.body_text or render.title or "").strip()
    if not text and content:
        text = (content.body_markdown or content.title or "").strip()
    source_post_id = content_item_id
    media_url: str | None = None
    media_urls: list[str] | None = None
    if content:
        if content.media_url and str(content.media_url).strip():
            media_url = str(content.media_url).strip()
        raw_list = content.media_urls
        if isinstance(raw_list, list):
            media_urls = [u for u in raw_list if isinstance(u, str) and u]
            if not media_urls:
                media_urls = None
    return PostPayload(
        source_post_id=source_post_id,
        text=text or " ",
        media_url=media_url,
        media_urls=media_urls,
    )


def _set_telegram_managed_image_type(session: Session, tenant_id: str, post: PostPayload) -> None:
    media_url = post.media_url or (post.media_urls[0] if post.media_urls else None)
    asset_id = managed_s3_media_asset_id(media_url) if media_url else None
    if asset_id is None:
        return
    asset = session.get(MediaAssetOrm, asset_id)
    if (
        asset is None
        or asset.tenant_id != tenant_id
        or asset.content_type not in _TELEGRAM_PHOTO_SIGNATURES
        or type(asset.byte_size) is not int
        or not 0 < asset.byte_size <= TELEGRAM_PHOTO_URL_MAX_BYTES
    ):
        return
    try:
        data = read_bounded_s3_media_object(asset.object_key, max_bytes=asset.byte_size)
        if len(data) != asset.byte_size or not data.startswith(_TELEGRAM_PHOTO_SIGNATURES[asset.content_type]):
            return
        if is_valid_telegram_photo(data, png=asset.content_type == "image/png"):
            post.media_type = "image"
    except (OSError, RuntimeError, ValidationError):
        # Classification failed before dispatch. Keep the existing document route.
        return


def _set_article_media(session: Session, content: ContentItemOrm, post: PostPayload) -> None:
    from postbridge.config import get_settings
    from postbridge.services.postbridge_workspace_content import SOURCE_TYPE, _load_extra

    extra = _load_extra(content.body_structured_json)
    if content.source_type != SOURCE_TYPE and extra.get("article_delivery") is not True:
        return
    post.link_url = extra.get("link_url") if isinstance(extra.get("link_url"), str) else None
    post.article_media = {}
    settings = get_settings()
    local_base = (settings.media_base_url or "").rstrip("/") + "/"
    for url in media_urls(post, limit=32):
        asset_id = managed_s3_media_asset_id(url)
        if asset_id:
            asset = session.get(MediaAssetOrm, asset_id)
        elif settings.media_storage_type == "local" and settings.media_base_url and url.startswith(local_base):
            key = unquote(url.removeprefix(local_base))
            asset = session.scalar(select(MediaAssetOrm).where(
                MediaAssetOrm.tenant_id == content.tenant_id, MediaAssetOrm.object_key == key).limit(1))
        else:
            continue
        if (asset and asset.tenant_id == content.tenant_id and asset.byte_size > 0
                and url == managed_media_url(asset.id, asset.object_key)):
            post.article_media[url] = ManagedPostMedia(asset.object_key, asset.content_type, asset.byte_size, asset.id)


class PublicationTargetExecutor:
    """Публикация одного publication_target через TargetPublisher."""

    def __init__(self, session: Session, publisher: TargetPublisher | None = None):
        self.session = session
        self._publisher = publisher

    def run(self, target_id: str, correlation_id: str | None = None) -> int:
        """
        Идемпотентно публикует target. Возвращает 1 при успешной публикации, 0 при пропуске.
        Бросает PostbridgeError при ошибке публикации (после перевода target в failed).
        """
        target = self.session.get(PublicationTargetOrm, target_id)
        if target is None:
            raise ValidationError(
                code="VALIDATION_PUBLICATION_TARGET_NOT_FOUND",
                message="publication target not found",
                details={"target_id": target_id},
            )

        if target.status == PUBLICATION_TARGET_PUBLISHED:
            return 0

        plan = self.session.get(PublicationPlanOrm, target.publication_plan_id)
        if plan is not None and plan.strategy == "editorial_photo":
            return 0
        _assert_target_policy(self.session, target)
        from postbridge.services.video_publication import approval_for_plan, approved_payload
        video_approval = approval_for_plan(self.session, target.publication_plan_id)
        text_attempt_id = uuid4().hex
        resuming_video = bool(video_approval and target.status == "processing")
        if video_approval:
            from postbridge.config import get_settings
            if not get_settings().video_publication_enabled:
                return 0

        if not claim_publication_target_pending(
            self.session, target_id, correlation_id=correlation_id, text_attempt_id=text_attempt_id
        ):
            logger.info("publication_target %s claim skipped (not pending)", target_id)
            return 0

        target = self.session.get(PublicationTargetOrm, target_id)
        if target is None:
            return 0

        manages_prepared_media = False
        prepared_media = None

        def pre_dispatch_failed(error):
            if video_approval:
                mark_publication_target_failed(self.session, target_id, error, correlation_id=correlation_id)
            else:
                mark_text_failure(self.session, target_id, text_attempt_id, error,
                                  outcome="not_sent", correlation_id=correlation_id,
                                  manages_prepared_media=manages_prepared_media)

        channel = self.session.get(ChannelOrm, target.channel_id)
        if channel is None:
            err = ValidationError(
                code="VALIDATION_CHANNEL_NOT_FOUND",
                message="channel not found for publication target",
                details={"channel_id": target.channel_id},
            )
            pre_dispatch_failed(err)
            raise err

        render = (
            self.session.get(RenderVariantOrm, target.render_variant_id)
            if target.render_variant_id
            else None
        )
        from postbridge.services import reviewed_publication

        reviewed = plan is not None and plan.strategy == reviewed_publication.STRATEGY
        tracking = None
        content: ContentItemOrm | None = None
        content_item_id_for_payload = target.id
        if render:
            content_item_id_for_payload = render.content_item_id
            content = self.session.get(ContentItemOrm, render.content_item_id)
        elif plan:
            content_item_id_for_payload = plan.content_item_id
            content = self.session.get(ContentItemOrm, plan.content_item_id)

        logger.info(
            "publication_target_run target_id=%s tenant_id=%s channel_id=%s platform=%s correlation_id=%s",
            target_id,
            target.tenant_id,
            channel.id,
            target.platform,
            correlation_id or "",
        )
        try:
            post = approved_payload(self.session, target, content, render, check_time=not resuming_video) or _build_post_payload(
                content_item_id=content_item_id_for_payload, render=render, content=content)
            if content is not None and content.tenant_id != target.tenant_id:
                raise ValidationError(code="VALIDATION_CONTENT_NOT_FOUND", message="Publication content not found")
            if reviewed:
                tracking, reviewed_link = reviewed_publication.verify_target(
                    self.session, target, channel, content, render, post,
                )
            if not video_approval and content is not None:
                _set_article_media(self.session, content, post)
            if reviewed:
                post.link_url = reviewed_link
            from postbridge.services.editorial_media import verify_scheduled_target
            editorial_media_approval = not video_approval and verify_scheduled_target(self.session, target, content, post)
            if target.platform == "telegram" and not video_approval and post.article_media is None:
                _set_telegram_managed_image_type(self.session, target.tenant_id, post)
            slug = _resolve_target_channel_slug(channel)
            from postbridge.services.video_target_recovery import requires_active_recovered_grant

            active_grant_required = video_approval is not None and requires_active_recovered_grant(
                self.session, video_approval, target,
            )
            if active_grant_required:
                cred_row = load_channel_credential_row(self.session, channel.id, target.tenant_id, active_only=True)
            else:
                cred_row = load_channel_credential_row(self.session, channel.id, target.tenant_id)
            if target.platform == "x":
                from postbridge.integrations.x.oauth import prepare_publish_credentials

                credentials = prepare_publish_credentials(self.session, channel, cred_row)
            else:
                credentials = decode_publish_credentials_for_platform(target.platform, cred_row)
            if active_grant_required and (not credentials or credentials.channel_id != slug.removeprefix("youtube/")):
                raise ValidationError("VIDEO_DESTINATION_UNAVAILABLE", "The recovered YouTube grant is unavailable")
            publisher = self._publisher or get_publisher(target.platform)
            if (target.platform == "instagram" and not video_approval and post.article_media
                    and content is not None and content.tenant_id == target.tenant_id):
                from postbridge.integrations.instagram.photo_preparation import prepare_managed_feed_photo
                prepare_managed_feed_photo(self.session, target.tenant_id, post)
                if any(asset.content_type == "video/mp4" for asset in post.article_media.values()):
                    from postbridge.integrations.instagram.reel_preparation import prepare_managed_article_reel

                    manages_prepared_media = True
                    asset_id = prepare_managed_article_reel(
                        self.session, target.tenant_id, post, target_id=target_id, attempt_id=text_attempt_id,
                    )
                    if asset_id is not None:
                        prepared_media = (target.tenant_id, asset_id)
        except PostbridgeError as exc:
            pre_dispatch_failed(exc)
            raise
        except Exception as exc:
            internal = InternalError("Unexpected publication preparation error", details={"target_id": target_id})
            pre_dispatch_failed(internal)
            raise internal from exc

        def unknown(error):
            self.session.rollback()
            row = self.session.get(PublicationTargetOrm, target_id)
            row.status, row.error_code, row.error_message = "unknown", "VIDEO_DELIVERY_UNKNOWN", error.message[:2048]
            row.updated_at = datetime.now(UTC)
            enqueue_publication_target_status_changed(self.session, row, correlation_id=correlation_id)
            self.session.commit()

        from postbridge.services.video_delivery_state import DeliveryPending, VideoDeliveryContext
        receipt = None
        if not video_approval:
            authorize = None
            try:
                if editorial_media_approval:
                    from postbridge.services.managed_output_policy import authorize_dispatch

                    try:
                        authorize = authorize_dispatch(self.session, target, content, text_attempt_id)
                    except PostbridgeError as exc:
                        pre_dispatch_failed(exc)
                        raise
                if authorize:
                    begin_text_dispatch(self.session, target_id, text_attempt_id, authorize=authorize)
                elif prepared_media is None:
                    begin_text_dispatch(self.session, target_id, text_attempt_id)
                else:
                    begin_text_dispatch(self.session, target_id, text_attempt_id, prepared_media=prepared_media)
            except PostbridgeError as exc:
                if manages_prepared_media or authorize:
                    pre_dispatch_failed(exc)
                raise
            if target.platform == "facebook" and post.article_media is not None:
                post.on_provider_acceptance = lambda external_id: checkpoint_provider_acceptance(
                    self.session, target_id, text_attempt_id, external_id)
        try:
            if video_approval and target.platform in {"youtube", "instagram", "tiktok"}:
                delivery = VideoDeliveryContext(self.session, target_id, video_approval.snapshot)
                receipt = publisher.publish_video(slug, post, credentials, delivery)
                external_id = receipt.external_id
            else:
                external_id = publisher.publish_post(slug, post, credentials=credentials)
            if video_approval and not external_id:
                raise InternalError("Video delivery returned no external identifier")
            if not video_approval and (not isinstance(external_id, (str, int))
                                       or isinstance(external_id, bool) or not str(external_id).strip()):
                raise InternalError("Publication returned no acknowledgement identifier")
        except DeliveryPending:
            target = self.session.get(PublicationTargetOrm, target_id)
            target.status, target.error_code, target.error_message = "processing", None, None
            target.updated_at = datetime.now(UTC)
            enqueue_publication_target_status_changed(self.session, target, correlation_id=correlation_id)
            self.session.commit()
            return 0
        except PostbridgeError as exc:
            if not video_approval:
                outcome = text_failure_outcome(exc)
                if prepared_media is not None:
                    from postbridge.services.publication_media_lifecycle import is_terminal_media_container

                    if not is_terminal_media_container(exc.details.get("provider_media_terminal")):
                        outcome = "unknown"
                mark_text_failure(self.session, target_id, text_attempt_id, exc, outcome=outcome,
                                  correlation_id=correlation_id, manages_prepared_media=manages_prepared_media)
                raise
            if video_approval and (exc.retryable or isinstance(exc, InternalError)):
                unknown(exc)
                raise
            mark_publication_target_failed(
                self.session, target_id, exc, correlation_id=correlation_id
            )
            raise
        except Exception as exc:
            internal = InternalError(
                "Unexpected publish error",
                details={
                    "exception_type": type(exc).__name__,
                    "target_id": target_id,
                },
            )
            if video_approval:
                unknown(internal)
            else:
                mark_text_failure(self.session, target_id, text_attempt_id, internal,
                                  outcome="unknown", correlation_id=correlation_id,
                                  manages_prepared_media=manages_prepared_media)
            raise internal from exc

        now = datetime.now(UTC)
        target = self.session.get(PublicationTargetOrm, target_id)
        if target:
            if not video_approval:
                write_text_delivery(self.session, target_id, "sent", attempt_id=text_attempt_id,
                                    telegram_album=post.telegram_album_receipt)
                if prepared_media is not None:
                    from postbridge.services.publication_media_lifecycle import finish_publication_media

                    finish_publication_media(self.session, target_id, text_attempt_id, sent=True)
            target.status = PUBLICATION_TARGET_PUBLISHED
            target.published_at = now
            target.external_post_id = str(external_id) if external_id else None
            if tracking is not None:
                reviewed_publication.record_delivery(self.session, tracking, external_id)
            if receipt:
                target.external_url = receipt.url
            elif (video_approval or (editorial_media_approval and target.platform == "telegram")) and external_id:
                raw_slug = slug.removeprefix("tg/").removeprefix("@")
                import re
                if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,}", raw_slug):
                    target.external_url = f"https://t.me/{raw_slug}/{external_id}"
            target.error_code = None
            target.error_message = None
            target.updated_at = now
            enqueue_publication_target_status_changed(
                self.session, target, correlation_id=correlation_id
            )
            if (video_approval or editorial_media_approval) and content:
                self.session.flush()
                remaining = self.session.scalar(select(PublicationTargetOrm.id).where(
                    PublicationTargetOrm.publication_plan_id == target.publication_plan_id,
                    PublicationTargetOrm.status != PUBLICATION_TARGET_PUBLISHED).limit(1))
                if remaining is None:
                    from postbridge.services.postbridge_workspace_content import _load_extra, _dump_extra
                    content.status = "published"
                    extra = _load_extra(content.body_structured_json)
                    extra["published_at"] = now.isoformat()
                    content.body_structured_json = _dump_extra(extra)
            self.session.commit()
        return 1
