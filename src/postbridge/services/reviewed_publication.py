"""Admit an exact reviewed destination set and keep an immutable receipt."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from postbridge.db import PublishedPostOrm
from postbridge.domain.errors import ExternalApiError, ValidationError
from postbridge.domain.models import PostPayload
from postbridge.integrations.media_download import article_media_type, media_urls
from postbridge.integrations.platform_policy import assert_platform_enabled
from postbridge.integrations.registry import RULE_POST_TEXT_LIMITS
from postbridge.integrations.telegram.publisher import validate_article_media
from postbridge.integrations.vk.publisher import MAX_WALL_ATTACHMENTS
from postbridge.models.domain import (
    AgentRunOrm, BridgeOrm, ChannelOrm, ContentItemOrm, PublicationPlanOrm, RenderVariantOrm, ReviewedPublicationOrm,
)
from postbridge.services.bridge_adaptation import adapt_post_for_bridge, resolve_bridge_adaptation_mode
from postbridge.services.live_sync_publish_service import article_bridge_supported
from postbridge.services.postbridge_workspace_content import (
    SOURCE_TYPE, content_item_to_api_dict, update_postbridge_content_item,
)
from postbridge.services.publication_planning import create_plan_and_targets_for_content_item
from postbridge.services.publication_target_executor import _resolve_target_channel_slug, _set_article_media
from postbridge.services.video_publication import reject_unapproved_route
from postbridge.storage.batch_import_run_store import BatchImportRunStore

STRATEGY = "reviewed_publication"
ADAPT_GRAPH = "reviewed_bridge_adapt"
RequestKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{1,128}$")]
_POST_JSON = TypeAdapter(dict)


def content_snapshot(row):
    return _POST_JSON.dump_python(content_item_to_api_dict(row), mode="json")


class ReviewedTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bridge_id: str = Field(min_length=1, max_length=64)
    target_channel_id: UUID
    platform: Literal["telegram", "vk"]
    external_id: str = Field(min_length=1, max_length=256)
    bridge_settings: dict | None

    adaptation_key: RequestKey | None = None
    adaptation_preview_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class ReviewedPublicationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_key: RequestKey
    workspace_id: str = Field(min_length=1, max_length=64)
    source_channel_id: UUID
    expected_post_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    targets: list[ReviewedTarget] = Field(min_length=1, max_length=50)


class ReviewedAdaptationRequest(ReviewedPublicationRequest):
    bridge_id: str = Field(min_length=1, max_length=64)
    delivery_text: str | None = Field(default=None, max_length=16_384)
    delivery_link_url: str | None = Field(default=None, max_length=2048)


def _digest(value):
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return sha256(canonical.encode()).hexdigest()


def _conflict(message):
    return ValidationError(code="REVIEWED_PUBLICATION_CONFLICT", message=message)


def _missing():
    return ValidationError(code="REVIEWED_PUBLICATION_NOT_FOUND", message="Publication or receipt not found")


def _unsupported(message):
    return ValidationError(code="REVIEWED_PUBLICATION_UNSUPPORTED", message=message)


def _receipt(session: Session, tenant_id: str, request_key: str):
    return session.scalar(select(ReviewedPublicationOrm).where(
        ReviewedPublicationOrm.tenant_id == tenant_id, ReviewedPublicationOrm.request_key == request_key,
    ))


def read_receipt(session: Session, tenant_id: str, content_id: str, request_key: str):
    row = _receipt(session, tenant_id, request_key)
    if row is None or row.receipt["item"]["id"] != content_id:
        raise _missing()
    return row.receipt


def reject_legacy_mutation(session, content):
    admitted = session.scalar(select(PublicationPlanOrm.id).where(
        PublicationPlanOrm.tenant_id == content.tenant_id, PublicationPlanOrm.content_item_id == content.id,
        PublicationPlanOrm.strategy == STRATEGY,
    ).limit(1))
    if admitted:
        raise _conflict("This post has reviewed destinations and requires a selected edit or delete")


def _source(source, workspace_id):
    return bool(source and (source.platform, source.status, source.external_id) ==
                ("postbridge", "connected", f"pb/{workspace_id}"))


def _verify_binding(bridge, channel, source_id, target):
    if (not bridge or not channel or bridge.source_channel_id != source_id
            or bridge.target_channel_id != str(target.target_channel_id)
            or (bridge.status, bridge.mode) != ("active", "live_sync")
            or channel.status != "connected"
            or (channel.platform, channel.external_id) != (target.platform, target.external_id)
            or _digest(bridge.settings_json) != _digest(target.bridge_settings)
            or _resolve_target_channel_slug(channel) != target.external_id):
        raise _conflict("A selected publication binding changed")
    assert_platform_enabled(channel.platform)
    if not article_bridge_supported(channel.platform, bridge.settings_json):
        raise _unsupported("Selected publication requires article delivery")


def _post_payload(session, item, projection):
    post = PostPayload(
        source_post_id=item.id, text=projection["content_plain"] or projection["content_md"] or "",
        media_url=projection["media_url"] or projection["cover_image_url"],
        media_urls=projection["media_urls"], link_url=projection["link_url"],
    )
    reject_unapproved_route(session, item.tenant_id, content_id=item.id,
                            urls=[post.media_url, *(post.media_urls or [])])
    return post


def _validate_payload(session, item, post, platforms):
    link = post.link_url
    _set_article_media(session, item, post)
    post.link_url = link
    urls = media_urls(post, limit=MAX_WALL_ATTACHMENTS + 1)
    if not urls:
        if not post.text.strip() and not post.link_url:
            raise _unsupported("The reviewed article has neither text nor media")
        return
    try:
        if "telegram" in platforms:
            validate_article_media(post, urls)
        if "vk" in platforms and (
            len(urls) > MAX_WALL_ATTACHMENTS
            or any(article_media_type(post, url, source="vk") == "video/mp4"
                   or post.article_media[url].byte_size > 50_000_000 for url in urls)
        ):
            raise _unsupported("VK article attachments must be supported wall photos")
    except ExternalApiError as exc:
        raise _unsupported(exc.message) from None


def _content(session, tenant_id, content_id):
    row = session.scalar(select(ContentItemOrm).where(
        ContentItemOrm.id == content_id, ContentItemOrm.tenant_id == tenant_id, ContentItemOrm.source_type == SOURCE_TYPE,
    ).with_for_update().execution_options(populate_existing=True))
    if row is None:
        raise _missing()
    return row


def _validate_intent(session, content, body):
    projection = content_snapshot(content)
    if projection["saas_workspace_id"] not in (None, body.workspace_id):
        raise _missing()
    if content.status != "draft" or projection["scheduled_publish_at"] or _digest(projection) != body.expected_post_sha256:
        raise _conflict("The draft changed or is already scheduled")
    if session.scalar(select(PublicationPlanOrm.id).where(
        PublicationPlanOrm.tenant_id == content.tenant_id, PublicationPlanOrm.content_item_id == content.id,
    ).limit(1)):
        raise _conflict("The draft already has a publication plan")

    source_id = str(body.source_channel_id)
    bridges = {row.id: row for row in session.scalars(select(BridgeOrm).where(
        BridgeOrm.tenant_id == content.tenant_id, BridgeOrm.id.in_([target.bridge_id for target in body.targets]),
    ).order_by(BridgeOrm.id).with_for_update())}
    target_ids = [str(target.target_channel_id) for target in body.targets]
    channels = {row.id: row for row in session.scalars(select(ChannelOrm).where(
        ChannelOrm.tenant_id == content.tenant_id, ChannelOrm.id.in_([source_id, *target_ids]),
    ).order_by(ChannelOrm.id).with_for_update())}
    if not _source(channels.get(source_id), body.workspace_id):
        raise _conflict("The workspace source changed")
    for target in body.targets:
        _verify_binding(bridges.get(target.bridge_id), channels.get(str(target.target_channel_id)), source_id, target)

    post = _post_payload(session, content, projection)
    _validate_payload(session, content, post, {target.platform for target in body.targets})
    source = {"text": post.text, "title": projection["title"], "summary": projection["summary"],
              "cta": projection["cta"], "link_url": post.link_url}
    return source, channels[source_id].external_id


def _request_data(body):
    for attr in ("bridge_id", "target_channel_id", "external_id"):
        if len({getattr(target, attr) for target in body.targets}) != len(body.targets):
            raise _unsupported("Selected bridges and destination channels must be distinct")
    return body.model_dump(mode="json")


def _intent_sha(body):
    return _digest({key: value for key, value in body.items() if key not in {
        "bridge_id", "delivery_text", "delivery_link_url", "targets",
    }} | {"targets": [{key: value for key, value in target.items() if key not in {
        "adaptation_key", "adaptation_preview_sha256",
    }} for target in body["targets"]]})


def _rule_render(session, tenant_id, source, target):
    if (target.adaptation_preview_sha256 or resolve_bridge_adaptation_mode(target.bridge_settings) != "rule_only"
            or _link_back_enabled(target.bridge_settings)):
        raise _conflict("The selected bridge requires a prepared adaptation receipt")
    return {"text": _adapt(session, tenant_id, source, target).text, "link_url": source["link_url"]}


def _link_back_enabled(settings):
    from postbridge.services.bridge_adaptation import _settings_dict

    value = _settings_dict(settings)
    nested = value.get("link_back")
    return isinstance(nested, dict) and bool(nested.get("enabled"))


def _adapt(session, tenant_id, source, target):
    try:
        return adapt_post_for_bridge(session, tenant_id=tenant_id, post=source, platform=target.platform,
                                     bridge_settings=target.bridge_settings)
    except ValueError:
        raise _unsupported("The reviewed article exceeds the publication payload limit") from None


def _adaptation_id(tenant_id, operation_key):
    return str(uuid5(NAMESPACE_URL, f"postbridge-reviewed-adaptation:{tenant_id}:{operation_key}"))


def _adaptation_run(session, tenant_id, content_id, operation_key):
    row = session.get(AgentRunOrm, _adaptation_id(tenant_id, operation_key))
    if (row is None or row.tenant_id != tenant_id or row.content_item_id != content_id
            or row.graph_name != ADAPT_GRAPH or not row.trace_json):
        raise _missing()
    return row


def _adaptation_receipt(row, record):
    receipt = record["receipt"]
    if receipt["state"] == "pending" and row.started_at < datetime.now(UTC) - timedelta(minutes=10):
        return {**receipt, "state": "unknown"}
    return receipt


def read_adaptation(session, tenant_id, content_id, operation_key):
    row = _adaptation_run(session, tenant_id, content_id, operation_key)
    return _adaptation_receipt(row, json.loads(row.trace_json))


def _with_required_link(text, url, platform):
    link = (url or "").strip()
    body = text.strip()
    if not link:
        return body
    result = body if link in body else "\n\n".join(filter(None, (body, link)))
    limit = RULE_POST_TEXT_LIMITS.get(platform)
    if limit is None or len(result) <= limit:
        return result
    if len(link) + 2 >= limit:
        return link[:limit]
    available = limit - len(link) - 2
    body = body.replace(link, "").strip()
    if len(body) > available:
        body = body[:available - 1].rstrip() + "…"
    return "\n\n".join(filter(None, (body, link)))


def prepare_adaptation(session, tenant_id, content_id, operation_key, body: ReviewedAdaptationRequest):
    frozen = _request_data(body)
    canonical_key = "adapt:" + sha256(f"{body.request_key}\0{body.bridge_id}".encode()).hexdigest()
    if operation_key != canonical_key:
        raise _conflict("The adaptation key does not match the reviewed operation and bridge")
    if any(target.adaptation_key or target.adaptation_preview_sha256 for target in body.targets):
        raise _unsupported("Adaptation preparation requires the original reviewed intent")
    try:
        request_hash = _digest(frozen)
    except ValueError:
        raise _unsupported("Selected publication contains non-finite settings") from None
    content = _content(session, tenant_id, content_id)
    run_id = _adaptation_id(tenant_id, operation_key)
    previous = session.get(AgentRunOrm, run_id)
    if previous:
        row = _adaptation_run(session, tenant_id, content_id, operation_key)
        record = json.loads(row.trace_json)
        if record["request_sha256"] != request_hash:
            raise _conflict("The adaptation key already belongs to a different reviewed request")
        return _adaptation_receipt(row, record)
    source, _ = _validate_intent(session, content, body)
    target = next((target for target in body.targets if target.bridge_id == body.bridge_id), None)
    if target is None:
        raise _conflict("The adaptation bridge is outside the reviewed destination set")
    if body.delivery_text is not None:
        source["text"] = body.delivery_text
    if body.delivery_link_url is not None:
        source["link_url"] = body.delivery_link_url
    if len(json.dumps(source, ensure_ascii=False)) > 500_000:
        raise _unsupported("The reviewed article exceeds the publication payload limit")
    mode = resolve_bridge_adaptation_mode(target.bridge_settings)
    receipt = {"state": "pending", "mode": mode, "adaptation_status": None, "text": None,
               "link_url": source["link_url"], "run_id": run_id, "gitsell_units": None,
               "fallback_used": None, "preview_sha256": None}
    record = {"receipt": receipt, "intent": _intent_sha(frozen), "request_sha256": request_hash, "bridge_id": body.bridge_id}
    session.add(AgentRunOrm(
        id=run_id, tenant_id=tenant_id, channel_id=str(target.target_channel_id), content_item_id=content_id,
        graph_name=ADAPT_GRAPH, trigger_type="api", status="running", trace_json=json.dumps(record),
        started_at=datetime.now(UTC),
    ))
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        if getattr(getattr(exc.orig, "diag", None), "constraint_name", None) == "agent_runs_pkey":
            raise _conflict("The adaptation key already belongs to a different reviewed request") from None
        raise

    result = _adapt(session, tenant_id, source, target)
    usage = (result.token_usage or {}).get("total_tokens")
    units = 0 if mode == "rule_only" else usage
    row = _adaptation_run(session, tenant_id, content_id, operation_key)
    if type(units) is int and units >= 0:
        receipt.update(state="ready", adaptation_status=result.status, gitsell_units=units,
                       fallback_used=result.fallback_used,
                       text=_with_required_link(result.text, source["link_url"], target.platform))
        receipt["preview_sha256"] = _digest({key: value for key, value in receipt.items() if key != "preview_sha256"})
        row.status = "completed"
        row.token_usage_json = json.dumps(result.token_usage or {})
    else:
        receipt["state"] = "unknown"
        row.status = "failed"
        row.error_code = "REVIEWED_ADAPTATION_RECONCILIATION_REQUIRED"
    row.completed_at = datetime.now(UTC)
    row.trace_json = json.dumps(record)
    session.commit()
    return receipt


def _render_for_target(session, tenant_id, content_id, intent, source, target):
    if not target.adaptation_key:
        return _rule_render(session, tenant_id, source, target)
    run = _adaptation_run(session, tenant_id, content_id, target.adaptation_key)
    record = json.loads(run.trace_json)
    receipt = record["receipt"]
    if (record["intent"] != intent or record["bridge_id"] != target.bridge_id
            or run.channel_id != str(target.target_channel_id) or receipt["state"] != "ready"):
        raise _conflict("The adaptation receipt does not match the reviewed draft and selected bridge")
    requires_confirmation = receipt["adaptation_status"] == "needs_review" or receipt["fallback_used"]
    if (target.adaptation_preview_sha256 and target.adaptation_preview_sha256 != receipt["preview_sha256"]
            or requires_confirmation and not target.adaptation_preview_sha256):
        raise _conflict("The selected adaptation preview must be confirmed")
    return receipt


def admit(session: Session, tenant_id: str, content_id: str, body: ReviewedPublicationRequest):
    frozen = _request_data(body)
    try:
        request_hash = _digest(frozen)
    except ValueError:
        raise _unsupported("Selected publication contains non-finite settings") from None
    content = _content(session, tenant_id, content_id)
    existing = _receipt(session, tenant_id, body.request_key)
    if existing is not None:
        if existing.receipt["item"]["id"] != content_id or existing.request_sha256 != request_hash:
            raise _conflict("The request key already belongs to a different reviewed publication")
        return existing.receipt

    source, source_external = _validate_intent(session, content, body)
    intent = _intent_sha(frozen)
    renders = [
        _render_for_target(session, tenant_id, content_id, intent, source, target) for target in body.targets
    ]
    post = _post_payload(session, content, content_snapshot(content))
    for target, rendering in zip(body.targets, renders, strict=True):
        post.text, post.link_url = rendering["text"], rendering["link_url"]
        _validate_payload(session, content, post, {target.platform})
    source_id = str(body.source_channel_id)
    target_ids = [str(target.target_channel_id) for target in body.targets]
    try:
        update_postbridge_content_item(session, row=content, status="published",
            live_sync_source_core_channel_id=source_id, saas_workspace_id=body.workspace_id)
        plan = create_plan_and_targets_for_content_item(
            session, tenant_id=tenant_id, content_item=content, channel_ids=target_ids, plan_strategy=STRATEGY,
        )
        for render_id, render in zip(plan.render_variant_ids, renders, strict=True):
            variant = session.get(RenderVariantOrm, render_id)
            variant.body_text = render["text"]
            variant.body_json = json.dumps({"link_url": render["link_url"]})
        session.refresh(content)
        projection = content_snapshot(content)
        receipt = {"item": projection, "publication_target_ids": plan.publication_target_ids, "request_key": body.request_key}
        session.add(ReviewedPublicationOrm(
            publication_plan_id=plan.publication_plan_id, tenant_id=tenant_id, request_key=body.request_key,
            request_sha256=request_hash, receipt=receipt, bindings={
                "source_channel_id": source_id, "workspace_id": body.workspace_id,
                "targets": {
                    target_id: {
                        "binding": target,
                        "render_id": render_id,
                        "render_sha256": _digest([render["text"], render["link_url"]]),
                    }
                    for target_id, target, render_id, render in zip(
                        plan.publication_target_ids, frozen["targets"], plan.render_variant_ids, renders, strict=True,
                    )
                },
            },
        ))
        for target in body.targets:
            session.add(PublishedPostOrm(source_channel=source_external,
                source_post_id=content_id, target_channel=target.external_id))
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        if getattr(getattr(exc.orig, "diag", None), "constraint_name", None) in {
            "uq_reviewed_publications_tenant_key", "uq_published_posts_source_target",
        }:
            raise _conflict("The request key or a selected destination already has a publication claim") from None
        raise
    return receipt


def verify_target(session, target, channel, content, render, post):
    receipt = session.get(ReviewedPublicationOrm, target.publication_plan_id)
    if receipt is None:
        raise _conflict("The reviewed publication receipt is missing")
    binding = receipt.bindings
    selection = binding["targets"].get(target.id)
    expected = selection["binding"] if selection else None
    if (not expected or receipt.tenant_id != target.tenant_id or content is None or render is None
            or (render.id, render.tenant_id, render.channel_id, render.content_item_id)
                != (selection["render_id"], target.tenant_id, target.channel_id, content.id)
            or content_snapshot(content) != receipt.receipt["item"]
            or (target.channel_id, target.platform) != (expected["target_channel_id"], expected["platform"])):
        raise _conflict("The reviewed publication changed before delivery")
    rendered_link = json.loads(render.body_json)["link_url"]
    if _digest([render.body_text, rendered_link]) != selection["render_sha256"]:
        raise _conflict("The rendered publication changed before delivery")
    source = session.get(ChannelOrm, binding["source_channel_id"])
    bridge = session.get(BridgeOrm, expected["bridge_id"])
    if (not _source(source, binding["workspace_id"]) or source.tenant_id != target.tenant_id
            or channel.tenant_id != target.tenant_id or not bridge or bridge.tenant_id != target.tenant_id):
        raise _conflict("A selected publication binding changed before delivery")
    _verify_binding(bridge, channel, source.id, ReviewedTarget.model_validate(expected))
    approved = _post_payload(session, content, receipt.receipt["item"])
    post.media_url, post.media_urls = approved.media_url, approved.media_urls
    post.text = render.body_text or " "
    return (source.external_id, content.id, expected["external_id"]), rendered_link


def record_delivery(session, tracking, external_id):
    BatchImportRunStore(session).update_max_message_id(*tracking, str(external_id))
