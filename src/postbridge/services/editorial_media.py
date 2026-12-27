"""A scheduled, explicitly authorized single-image delivery for a ready draft."""

from datetime import UTC, datetime
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from postbridge.agent.scheduling import next_run_at_from_cron
from postbridge.agent.storage import _load_json, resolve_agent_policy
from postbridge.config import get_settings
from postbridge.domain.errors import PostbridgeError, ValidationError
from postbridge.domain.models import PostPayload
from postbridge.integrations.media_download import article_media_type, media_urls, read_article_media
from postbridge.integrations.platform_policy import is_platform_enabled
from postbridge.models.domain import AgentTaskOrm, BridgeOrm, ChannelOrm, ContentItemOrm, PublicationPlanOrm, PublicationTargetOrm
from postbridge.services.bridge_adaptation import adapt_post_for_bridge, resolve_bridge_adaptation_mode
from postbridge.services.live_sync_publish_service import article_bridge_supported
from postbridge.services.postbridge_workspace_content import SOURCE_TYPE, _dump_extra, _load_extra
from postbridge.services.publication_planning import create_plan_and_targets_for_content_item
from postbridge.services.video_publication import fingerprint

STRATEGY = "editorial_media"
_IMAGE_TARGETS = {"telegram", "max", "facebook", "instagram", "mastodon", "bluesky", "vk", "x"}


class EditorialMediaConsent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    confirmed: Literal[True]
    bridge_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")
    target_channel_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")
    target_external_id: str = Field(min_length=1, max_length=256)
    settings_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


def _diagnostic(reason: str, message: str) -> ValidationError:
    return ValidationError(code=f"EDITORIAL_MEDIA_{reason}", message=message)


def _reviewed_route(session, task, *, allow_paused=False):
    try:
        consent = EditorialMediaConsent.model_validate(_load_json(task.task_config_json).get(STRATEGY))
    except ValueError:
        raise _diagnostic("CONSENT_REQUIRED", "Confirm one reviewed bridge for this draft") from None
    eligible = task.status == "active" or (allow_paused and task.status == "paused")
    if not task.created_by or not eligible or task.autonomy_mode != "guarded_auto_publish":
        raise _diagnostic("CONSENT_REQUIRED", "The schedule no longer permits automatic delivery")
    policy, _ = resolve_agent_policy(session, tenant_id=task.tenant_id, channel_id=task.channel_id, mode=task.autonomy_mode)
    if policy.requires_review or not policy.auto_dispatch:
        raise _diagnostic("CONSENT_REQUIRED", "The current policy requires review before delivery")
    bridge = session.get(BridgeOrm, consent.bridge_id, populate_existing=True)
    source = session.get(ChannelOrm, task.channel_id, populate_existing=True)
    target = session.get(ChannelOrm, bridge.target_channel_id, populate_existing=True) if bridge else None
    if (bridge is None or bridge.tenant_id != task.tenant_id or bridge.source_channel_id != task.channel_id
            or bridge.saas_user_id != task.created_by or bridge.status != "active" or bridge.mode != "live_sync"
            or fingerprint(bridge.settings_json or {}) != consent.settings_hash
            or source is None or source.tenant_id != task.tenant_id or source.platform != SOURCE_TYPE
            or source.kind != "source" or source.status != "connected"
            or target is None or target.tenant_id != task.tenant_id or target.kind != "destination"
            or target.status != "connected" or not target.external_id
            or target.id != consent.target_channel_id or target.external_id != consent.target_external_id
            or target.platform not in _IMAGE_TARGETS or not is_platform_enabled(target.platform)
            or not article_bridge_supported(target.platform, bridge.settings_json)):
        raise _diagnostic("BRIDGE_CHANGED", "The selected image bridge is no longer available or matches a different configuration")
    if resolve_bridge_adaptation_mode(bridge.settings_json) != "rule_only":
        raise _diagnostic("REVIEW_REQUIRED", "Review the draft manually when the selected bridge uses AI adaptation")
    return consent, bridge, target


def _route(session, task, *, allow_paused=False):
    consent, bridge, target = _reviewed_route(session, task, allow_paused=allow_paused)
    from postbridge.services.material_selections import _assert_actor
    settings = get_settings()
    if settings.postbridge_app_mode == "saas" and not (settings.saas_base_url and settings.status_event_webhook_token):
        raise _diagnostic("CONSENT_REQUIRED", "The schedule owner's workspace permission could not be verified")
    try:
        _assert_actor(task)
    except (PostbridgeError, httpx.HTTPError):
        raise _diagnostic("CONSENT_REQUIRED", "The schedule owner's workspace permission could not be verified") from None
    return consent, bridge, target


def _content_fingerprint(content, post):
    return fingerprint([content.title, content.body_markdown, post.link_url, media_urls(post, limit=2)])


def _check_image(post):
    urls = media_urls(post, limit=2)
    if len(urls) != 1:
        raise _diagnostic("IMAGE_REQUIRED", "The draft must have one ready managed image")
    try:
        media_type = article_media_type(post, urls[0], source="postbridge")
    except PostbridgeError:
        raise _diagnostic("IMAGE_REQUIRED", "The draft must have one ready managed image") from None
    if media_type not in {"image/jpeg", "image/png"}:
        raise _diagnostic("IMAGE_REQUIRED", "The draft must have one ready JPEG or PNG")
    try:
        read_article_media(post, urls[0], source="postbridge", max_bytes=10 * 1024 * 1024)
    except PostbridgeError:
        raise _diagnostic("IMAGE_REQUIRED", "The managed image is unavailable or invalid") from None


def schedule_ready_draft(session, *, tenant_id: str, task_id: str, scheduled_for: str | None) -> dict:
    from postbridge.services.publication_target_executor import _set_article_media

    task = session.scalar(select(AgentTaskOrm).where(
        AgentTaskOrm.id == task_id, AgentTaskOrm.tenant_id == tenant_id,
    ).with_for_update().execution_options(populate_existing=True))
    now = datetime.now(UTC)
    if task is None or task.status != "active" or not task.next_run_at or STRATEGY not in _load_json(task.task_config_json):
        return {}
    due = task.next_run_at
    if due.tzinfo is None:
        due = due.replace(tzinfo=UTC)
    if scheduled_for is None or due > now:
        return {}
    try:
        occurrence = datetime.fromisoformat(scheduled_for)
    except ValueError:
        return {}
    if occurrence != due:
        return {}
    from postbridge.services import editorial_fiction, prepared_editorial_stock, ready_release_buffer

    buffered = None
    content_id = task.content_item_id
    row = ready_release_buffer._buffer(session, task)
    config = _load_json(task.task_config_json)
    original_editorial = config.get(prepared_editorial_stock.INTENT) is True
    if editorial_fiction.KEY in config and (not original_editorial or task.content_item_id):
        return {"diagnostic": "EDITORIAL_FICTION_REVIEW_REQUIRED"}
    if original_editorial:
        if not prepared_editorial_stock.is_prepared(row):
            task.last_run_at = now
            task.next_run_at = next_run_at_from_cron(task.schedule_cron, base=now, timezone=task.timezone)
            session.commit()
            return {"diagnostic": "READY_BUFFER_ORIGINAL_EDITORIAL_REQUIRED"}
    if row is not None:
        deadline = next_run_at_from_cron(task.schedule_cron, base=due, timezone=task.timezone)
        if deadline is None:
            task.next_run_at = None
            session.commit()
            return {"diagnostic": "READY_BUFFER_SCHEDULE_REQUIRED"}
        from postbridge.services.ready_release_outcomes import bind_editorial_plan, record_slot

        slot = ready_release_buffer.ReleaseSlot(opens_at=due, slot_at=due, deadline_at=deadline)
        buffered = ready_release_buffer.claim(session, tenant_id, task_id, slot, now=now)
        record_slot(session, task, slot, buffered, now=now)
        if buffered["state"] == "claimed" and now < deadline:
            content_id = buffered["issue"]["content_item_id"]
        else:
            task.last_run_at = now
            task.next_run_at = next_run_at_from_cron(task.schedule_cron, base=now, timezone=task.timezone)
            session.commit()
            return {"diagnostic": buffered.get("code") or (buffered.get("last_shortage") or {}).get("code")
                    or "READY_BUFFER_NO_READY_ISSUE"}
    task.last_run_at = now
    task.next_run_at = next_run_at_from_cron(task.schedule_cron, base=now, timezone=task.timezone)
    content = session.scalar(select(ContentItemOrm).where(
        ContentItemOrm.id == content_id, ContentItemOrm.tenant_id == tenant_id,
        ContentItemOrm.source_type == SOURCE_TYPE,
    ).with_for_update().execution_options(populate_existing=True))
    if content is None:
        session.commit()
        return {"diagnostic": "EDITORIAL_MEDIA_DRAFT_REQUIRED"}
    # A content-row lock serializes release creation, including two distinct
    # schedules pointing to the same draft. A published/unknown target is reused.
    existing = session.execute(select(PublicationPlanOrm.id, PublicationTargetOrm.id, PublicationTargetOrm.status).join(
        PublicationTargetOrm, PublicationTargetOrm.publication_plan_id == PublicationPlanOrm.id,
    ).where(PublicationPlanOrm.tenant_id == tenant_id, PublicationPlanOrm.content_item_id == content.id,
            PublicationPlanOrm.strategy == STRATEGY).limit(1)).first()
    if existing is not None:
        if buffered:
            reference = _load_extra(content.body_structured_json).get(STRATEGY, {})
            if reference.get("ready_release_id") != buffered["release_id"]:
                session.commit()
                return {"diagnostic": "EDITORIAL_MEDIA_REVIEW_REQUIRED"}
            bind_editorial_plan(session, task, due, buffered["release_id"], existing[0])
        session.commit()
        return {"content_item_id": content.id, "publication_target_id": existing[1], "status": existing[2]}
    if content.status != "draft":
        session.commit()
        return {"content_item_id": content.id, "diagnostic": "EDITORIAL_MEDIA_DRAFT_REQUIRED"}

    post = PostPayload(content.id, content.body_markdown or "", content.media_url, content.media_urls)
    _set_article_media(session, content, post)
    extra = _load_extra(content.body_structured_json)
    managed = buffered["issue"].get("managed_output") if buffered else None
    try:
        if extra.get("scheduled_publish_at"):
            raise _diagnostic("REVIEW_REQUIRED", "The draft already has a separate publication schedule")
        consent, bridge, target = _route(session, task)
        if not post.text.strip():
            raise _diagnostic("DRAFT_REQUIRED", "The draft needs publishable text")
        if not managed:
            _check_image(post)
        if buffered and (
            buffered["issue"]["content_hash"] != _content_fingerprint(content, post)
            or buffered["issue"]["target_channel_id"] != target.id
            or buffered["issue"]["consent"] != consent.model_dump(mode="json")
        ):
            raise _diagnostic("REVIEW_REQUIRED", "The ready draft changed before publication")
        fiction = editorial_fiction.profile_for(task) is not None
        exact_caption = fiction or bool(managed)
        with session.begin_nested():
            adaptation = adapt_post_for_bridge(session, tenant_id=tenant_id,
                post={"text": post.text, "title": None if exact_caption else content.title,
                      "summary": None if exact_caption else extra.get("summary"),
                      "cta": None if exact_caption else extra.get("cta"), "link_url": post.link_url},
                platform=target.platform, bridge_settings=bridge.settings_json, target_channel_id=target.id,
                content_item_id=content.id)
            if adaptation.status != "ready" or not adaptation.text.strip():
                raise _diagnostic("REVIEW_REQUIRED", "The bridge text needs review")
            if exact_caption and (adaptation.text != post.text or post.link_url):
                if fiction:
                    raise editorial_fiction.failure("REVIEW_REQUIRED", "The final bridge caption would change the reviewed scene")
                raise _diagnostic("REVIEW_REQUIRED", "The bridge would change the reviewed caption")
            chain = create_plan_and_targets_for_content_item(session, tenant_id=tenant_id, content_item=content,
                channel_ids=[target.id], plan_strategy=STRATEGY)
            from postbridge.models.domain import RenderVariantOrm
            from postbridge.services.postbridge_scheduled_publish import _preserve_link_url
            render = session.get(RenderVariantOrm, chain.render_variant_ids[0])
            render.body_text = _preserve_link_url(adaptation.text, post.link_url)
            if buffered:
                bind_editorial_plan(session, task, due, buffered["release_id"], chain.publication_plan_id)
            extra[STRATEGY] = {
                "task_id": task.id, "target_id": target.id, "external_id": target.external_id,
                "consent": consent.model_dump(mode="json"), "plan_id": chain.publication_plan_id,
                "scheduled_for": due.astimezone(UTC).isoformat(), "content_hash": _content_fingerprint(content, post),
                "render_hash": fingerprint(render.body_text),
                **({"ready_release_id": buffered["release_id"]} if buffered else {}),
                **({"managed_output": managed} if managed else {}),
            }
            if managed:
                extra["live_sync_source_core_channel_id"] = task.channel_id
        extra.pop("editorial_media_diagnostic", None)
        result = {"content_item_id": content.id, "publication_target_id": chain.publication_target_ids[0], "status": "pending"}
    except PostbridgeError as exc:
        extra["editorial_media_diagnostic"] = exc.code
        result = {"content_item_id": content.id, "status": "draft", "diagnostic": exc.code}
    content.body_structured_json = _dump_extra(extra)
    session.commit()
    return result


def verify_scheduled_target(session, target, content, post) -> bool:
    plan = session.get(PublicationPlanOrm, target.publication_plan_id)
    if plan is None or plan.strategy != STRATEGY:
        return False
    snapshot = _load_extra(content.body_structured_json).get(STRATEGY) if content else None
    if (not isinstance(snapshot, dict) or content.status != "draft" or snapshot.get("plan_id") != plan.id
            or _load_extra(content.body_structured_json).get("scheduled_publish_at")):
        raise _diagnostic("REVIEW_REQUIRED", "The authorized image draft is no longer available")
    task = session.get(AgentTaskOrm, snapshot.get("task_id")) if snapshot.get("task_id") else None
    if task is None or task.tenant_id != target.tenant_id:
        raise _diagnostic("CONSENT_REQUIRED", "The image schedule is no longer available")
    release_id = snapshot.get("ready_release_id")
    if release_id:
        from postbridge.services.ready_release_buffer import permits_editorial_delivery
        if not permits_editorial_delivery(session, task, release_id=release_id, content_id=content.id,
                                         target_id=target.channel_id, slot=snapshot.get("scheduled_for"),
                                         now=datetime.now(UTC)):
            raise _diagnostic("CONSENT_REQUIRED", "The ready release is unavailable for this slot")
    elif task.content_item_id != content.id:
        raise _diagnostic("CONSENT_REQUIRED", "The image schedule is no longer available")
    consent, _, channel = _route(session, task)
    if (consent.model_dump(mode="json") != snapshot.get("consent") or channel.id != target.channel_id
            or channel.id != snapshot.get("target_id") or channel.external_id != snapshot.get("external_id")
            or _content_fingerprint(content, post) != snapshot.get("content_hash")
            or fingerprint(post.text) != snapshot.get("render_hash")):
        raise _diagnostic("REVIEW_REQUIRED", "The confirmed image draft or bridge has changed")
    from postbridge.services import editorial_fiction

    if editorial_fiction.profile_for(task) is not None and (not release_id or
            post.text != content.body_markdown or post.link_url):
        raise editorial_fiction.failure("REVIEW_REQUIRED", "The outgoing caption differs from the reviewed scene")
    if managed := snapshot.get("managed_output"):
        from postbridge.models.ready_release import ReadyReleaseOrm

        item = session.get(ReadyReleaseOrm, release_id) if release_id else None
        assets = [post.article_media.get(url) for url in media_urls(post, limit=len(managed) + 1)]
        if (not item or (item.issue.get("snapshot") or {}).get("managed_output") != managed
                or len(assets) != len(managed) or any(
                    not asset or asset.asset_id != proof["asset_id"] or asset.content_type != proof["content_type"]
                    for asset, proof in zip(assets, managed, strict=True))):
            raise _diagnostic("REVIEW_REQUIRED", "The approved attachment order or types changed")
        for asset, proof in zip(assets, managed, strict=True):
            asset.approved_sha256 = proof["sha256"]
    else:
        _check_image(post)
    return True
