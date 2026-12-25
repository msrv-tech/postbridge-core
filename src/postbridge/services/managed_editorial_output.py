"""Review a managed editorial draft for one existing prepared release."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select
from typing import Literal

from postbridge.domain.models import PostPayload
from postbridge.integrations.media_download import media_urls, read_article_media
from postbridge.models.domain import ContentItemOrm, PublicationPlanOrm
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.services import editorial_media, ready_release_buffer as buffer
from postbridge.services.postbridge_workspace_content import SOURCE_TYPE, _load_extra
from postbridge.services.video_publication import fingerprint
from postbridge.services.video_schedules import utc

KEY = "managed_output"


class ManagedOutputPreparation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    purpose: Literal["editorial_output"]
    actor_user_id: str = Field(min_length=1, max_length=128)
    artifact_id: UUID
    content_item_id: UUID
    scheduled_for: AwareDatetime


def _current(db, task, item=None):
    row = buffer._buffer(db, task)
    policy = row.settings.get(KEY) if row and row.settings.get("source_mode") == "prepared_editorial" else None
    if not policy or task.status != "active" or not task.next_run_at:
        raise buffer._error("CONSENT_REQUIRED", "Enable the managed editorial output on an active schedule")
    if item is not None and (item.task_id != task.id or item.policy_hash != buffer._policy(task, row)):
        raise buffer._error("POLICY_CHANGED", "The editorial output policy has changed")
    return row, buffer.ManagedOutputPolicy.model_validate(policy)


def _draft(db, task, content_id, *, allow_plan=False):
    from postbridge.services.publication_target_executor import _set_article_media

    content = db.get(ContentItemOrm, content_id, populate_existing=True)
    extra = _load_extra(content.body_structured_json) if content else {}
    if (not content or content.tenant_id != task.tenant_id or content.author_user_id != task.created_by
            or content.source_type != SOURCE_TYPE or content.status != "draft"
            or extra.get("scheduled_publish_at")
            or extra.get("live_sync_source_core_channel_id") not in (None, task.channel_id)):
        raise buffer._error("ISSUE_CHANGED", "The output must be an unassigned draft owned by this schedule")
    if not allow_plan and db.scalar(select(PublicationPlanOrm.id).where(
            PublicationPlanOrm.tenant_id == task.tenant_id, PublicationPlanOrm.content_item_id == content_id).limit(1)):
        raise buffer._error("ISSUE_CHANGED", "The draft already has a publication plan")
    post = PostPayload(content.id, content.body_markdown or "", content.media_url, content.media_urls)
    _set_article_media(db, content, post)
    return content, post


def _snapshot(db, task, item, *, allow_plan=False, verify_frames=False):
    from postbridge.agent.storage import resolve_agent_policy, resolve_agent_workspace_policy
    from postbridge.integrations.telegram.photo_validation import is_valid_telegram_photo
    from postbridge.integrations.telegram.publisher import MAX_NATIVE_ARTICLE_ATTACHMENTS, validate_article_media
    from postbridge.services.prepared_editorial_stock import draft_hash

    row, policy = _current(db, task, item)
    receipt = item.issue["production_receipt"]
    content, post = _draft(db, task, receipt["content_item_id"], allow_plan=allow_plan)
    consent, bridge, target = editorial_media._route(db, task)
    if target.platform != "telegram" or policy.max_images > MAX_NATIVE_ARTICLE_ATTACHMENTS:
        raise buffer._error("CONSENT_REQUIRED", "This reviewed output needs a native image bridge")

    from postbridge.i18n.service import get_i18n

    locale = get_i18n().resolve_locale(explicit=content.language)
    label = policy.disclosure_by_language.get(locale.locale) if locale.source == "explicit" else None
    first_line = post.text.partition("\n")[0]
    if (not post.text.strip() or post.link_url
            or policy.disclosure_by_language and (not label or first_line != label)):
        raise buffer._error("ISSUE_CHANGED", "Provide a complete exact caption with the configured disclosure")
    urls = media_urls(post, limit=policy.max_images + 1)
    raw_order = content.media_urls or ([content.media_url] if content.media_url else [])
    if not policy.min_images <= len(urls) <= policy.max_images or urls != raw_order:
        raise buffer._error("MATERIALS_CHANGED", "The draft needs the ordered approved images")
    types, caption = validate_article_media(post, urls)
    if caption != post.text or any(mime not in {"image/jpeg", "image/png"} for mime in types):
        raise buffer._error("ISSUE_CHANGED", "The native caption or image type is outside the reviewed format")
    outputs = []
    for url in urls:
        image = read_article_media(post, url, source="telegram", max_bytes=10 * 1024 * 1024)
        if verify_frames and not is_valid_telegram_photo(image.data, png=image.content_type == "image/png"):
            raise buffer._error("MATERIALS_CHANGED", "The managed photo cannot be decoded within the native limits")
        media = post.article_media[url]
        outputs.append({"asset_id": media.asset_id, "sha256": sha256(image.data).hexdigest(),
                        "content_type": image.content_type})
    if len({output["sha256"] for output in outputs}) != len(outputs):
        raise buffer._error("MATERIALS_CHANGED", "Each image in the output must be distinct")
    scope = {"tenant_id": task.tenant_id, "channel_id": task.channel_id}
    _, editorial_policy = resolve_agent_policy(db, **scope, mode=task.autonomy_mode)
    _, workspace_policy = resolve_agent_workspace_policy(db, **scope)
    return {
        "kind": "editorial", "content_item_id": content.id, "content_hash": editorial_media._content_fingerprint(content, post),
        "bridge_id": bridge.id, "target_channel_id": target.id, "consent": consent.model_dump(mode="json"),
        "managed_output": outputs, "artifact_id": receipt["artifact_id"], "draft_hash": draft_hash(content),
        "scheduled_for": item.material["scheduled_for"], "policy_hash": buffer._policy(task, row),
        "language": content.language, "disclosure": label,
        "editorial_policy_hash": fingerprint([editorial_policy, workspace_policy]),
    }


def _find(db, task, release_id):
    item = db.get(ReadyReleaseOrm, release_id, populate_existing=True)
    if not item or item.task_id != task.id or KEY not in item.material:
        raise buffer._error("NOT_FOUND", "Editorial preparation not found")
    return item


def is_preparation(db, task_id, release_id):
    item = db.get(ReadyReleaseOrm, release_id)
    return bool(item and item.task_id == task_id and KEY in item.material)


def _response(item):
    issue = item.issue or {}
    state = "awaiting_review" if item.status == "preparing" else item.status
    return {"run_id": item.id, "release_id": item.id, "state": state,
            "review_hash": issue["review_hash"], "decision": issue.get("decision"),
            "output_set": issue["candidate"]["managed_output"], "content_item_id": issue["candidate"]["content_item_id"]}


def stage(db, tenant, task_id, body, *, now=None):
    from postbridge.services.prepared_editorial_stock import stage_or_observe

    now = now or datetime.now(UTC)
    task = buffer._task(db, tenant, task_id, lock=True)
    row, _ = _current(db, task)
    if task.created_by != body.actor_user_id:
        raise buffer._error("CONSENT_REQUIRED", "The current schedule owner is required")
    requested = body.scheduled_for.astimezone(UTC)
    slot_id = str(uuid5(NAMESPACE_URL, f"postbridge:{fingerprint(['prepared_editorial', tenant, task.id, requested.isoformat()])}"))
    candidate = {"kind": "editorial", KEY: True, "content_item_id": str(body.content_item_id),
                 "artifact_id": str(body.artifact_id), "release_id": slot_id}
    item = db.get(ReadyReleaseOrm, slot_id, populate_existing=True)
    if item is not None and item.policy_hash != buffer._policy(task, row):
        raise buffer._error("POLICY_CHANGED", "The preparation has another policy")
    editorial_media._route(db, task)
    if item is not None and item.material.get(KEY):
        if item.issue["production_receipt"] != candidate:
            raise buffer._error("ISSUE_CHANGED", "The slot already has a different prepared artifact")
        return _response(item)
    due = utc(task.next_run_at)
    if requested != due or not due - timedelta(minutes=row.settings["lead_minutes"]) <= now < due:
        raise buffer._error("DEADLINE_MISSED", "Choose the current preparation window")
    with db.begin_nested():
        stage_or_observe(db, task, row, now)
        item = db.get(ReadyReleaseOrm, slot_id, populate_existing=True)
        if not item or item.status != "preparing" or item.issue["production_receipt"] != {"kind": "editorial"}:
            raise buffer._error("ISSUE_CHANGED", "The slot already has a preparation")
        item.material = {**item.material, KEY: True}
        item.issue = {"production_receipt": candidate}
        frozen = _snapshot(db, task, item, verify_frames=True)
        item.material = {**item.material, "asset_ids": [entry["asset_id"] for entry in frozen[KEY]]}
        item.issue = {**item.issue, "candidate": frozen, "review_hash": fingerprint(frozen)}
        buffer._update_status(db, row, "READY_BUFFER_REVIEW_REQUIRED", stage="approval", attempts=0,
                              slots_missing=1, now=now)
    return _response(item)

def read_review(db, tenant, task_id, release_id):
    task = buffer._task(db, tenant, task_id, lock=False)
    return _response(_find(db, task, release_id))


def _require_fresh(db, task, snapshot):
    from postbridge.services.topic_novelty import Topic, TopicHistory, lock_channel

    lock_channel(db, task.tenant_id, task.channel_id)
    content = db.get(ContentItemOrm, snapshot["content_item_id"], populate_existing=True)
    novelty = TopicHistory(db, task.tenant_id, task.channel_id, exclude_content_ids=(content.id,)).compare(
        Topic(content.title or "", body=content.body_markdown or ""))
    if novelty["decision"] != "fresh":
        raise buffer._error("TOPIC_INDEX_PENDING" if novelty["decision"] == "pending" else "TOPIC_REPEAT",
                            "Wait for a fresh editorial output")


def resolve_review(db, tenant, task_id, release_id, body):
    task = buffer._task(db, tenant, task_id, lock=True)
    item = _find(db, task, release_id)
    row, _ = _current(db, task, item)
    if task.created_by != body.actor_user_id:
        raise buffer._error("CONSENT_REQUIRED", "The current schedule owner is required")
    editorial_media._route(db, task)
    if item.issue["review_hash"] != body.expected_review_hash:
        raise buffer._error("ISSUE_CHANGED", "Reload the exact output before review")
    decision = body.model_dump(mode="json")
    if prior := item.issue.get("decision"):
        if prior == body.decision and item.issue["decision_input"] == decision:
            return _response(item)
        raise buffer._error("ISSUE_CHANGED", "This output already has an editorial decision")
    if (item.status != "preparing" or utc(task.next_run_at).isoformat() != item.material["scheduled_for"]
            or utc(task.next_run_at) <= datetime.now(UTC)):
        raise buffer._error("DEADLINE_MISSED", "This output is no longer open for review")
    snapshot = _snapshot(db, task, item)
    if fingerprint(snapshot) != item.issue["review_hash"]:
        raise buffer._error("ISSUE_CHANGED", "The exact draft or images changed before confirmation")
    if body.decision == "approved":
        if not body.rights_and_attribution_confirmed:
            raise buffer._error("CONSENT_REQUIRED", "Confirm the rights and credit for every managed output")
        _require_fresh(db, task, snapshot)
        item.status = "ready"
        item.issue = {**item.issue, "snapshot": snapshot, "hash": fingerprint(snapshot)}
        buffer._update_status(db, row, None, stage="approval", attempts=0, slots_missing=0, now=datetime.now(UTC))
    else:
        item.status = "invalidated"
    item.issue = {**item.issue, "decision": body.decision, "decision_input": decision}
    db.flush()
    return _response(item)


def approved_snapshot(db, task, receipt, material, *, dispatch=False):
    item = _find(db, task, receipt["release_id"])
    if item.material != material or item.issue["production_receipt"] != receipt or item.issue.get("decision") != "approved":
        raise buffer._error("ISSUE_CHANGED", "This exact output needs owner review")
    snapshot = _snapshot(db, task, item, allow_plan=dispatch)
    if fingerprint(snapshot) != item.issue["review_hash"]:
        raise buffer._error("ISSUE_CHANGED", "The reviewed draft or managed bytes changed")
    if not dispatch:
        _require_fresh(db, task, snapshot)
    return snapshot
