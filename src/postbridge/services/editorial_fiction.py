"""A task-bound collection of whole, explicitly reviewed fictional scenes."""

import json
import re
import unicodedata
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError as SchemaError, model_validator
from sqlalchemy import select

from postbridge.agent.policies import evaluate_policy_guardrails
from postbridge.agent.storage import (
    _load_json, create_agent_run, mark_run_completed, mark_run_failed, mark_run_started,
    resolve_agent_policy, resolve_agent_workspace_policy,
)
from postbridge.agent.tools import fingerprint_text
from postbridge.domain.errors import ValidationError
from postbridge.integrations.material_mcp import OccurrenceStopped
from postbridge.models.domain import ContentItemOrm, MediaAssetOrm
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.services import ready_release_buffer as buffer
from postbridge.infrastructure.media_storage import managed_media_url, read_media_object
from postbridge.services.postbridge_workspace_content import SOURCE_TYPE
from postbridge.services.topic_novelty import Topic, TopicHistory, lock_channel
from postbridge.services.video_publication import fingerprint

KEY = "editorial_fiction"
VERSION = "reviewed_scenes_v1"
LABELS = {"ru": "Вымышленная сцена", "en": "Fictional scene"}
# These are fail-closed signals, in addition to the owner's whole-scene review.
ATTRIBUTION = re.compile(
    r"(?i)\b(?:according to|quoted|official(?:ly)?|confirmed|reports? (?:say|show)|staff memo|"
    r"по словам|согласно|цитат[аыу]|официально|подтвердил[аи]?|сообщил[аи]?|служебная записка)\b"
)
PUBLISHERS_WITH_EXACT_CAPTIONS = {"telegram", "max"}
INDEX_BATCH_SCENES = 2
PLAIN = {"ru": re.compile(r"[А-Яа-яЁё ,.!?\-]+"), "en": re.compile(r"[A-Za-z ,.!?\-]+")}


class Scene(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    title: str = Field(min_length=1, max_length=120)
    body: str = Field(min_length=1, max_length=800)
    media_asset_id: UUID | None = None
    media_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal["reviewed_scenes_v1"]
    confirmed: StrictBool
    locale: Literal["en", "ru"]
    scenes: list[Scene] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def reviewed_dialogue(self):
        if not self.confirmed or len({scene.id for scene in self.scenes}) != len(self.scenes):
            raise ValueError("Confirm a collection with unique scene IDs")
        alphabet = PLAIN[self.locale]
        for scene in self.scenes:
            if (scene.media_asset_id is None) != (scene.media_sha256 is None):
                raise ValueError("Provide the approved managed still and its byte digest together")
            lines = scene.body.split("\n")
            if (not alphabet.fullmatch(scene.title) or scene.title != scene.title.strip()
                    or not 2 <= len(lines) <= 12 or ATTRIBUTION.search(scene.title + " " + scene.body)
                    or re.search(r"[^\W\d_]\.[^\W\d_]", scene.title + " " + scene.body)):
                raise ValueError("Use reviewed plain fictional dialogue")
            for line in lines:
                role, separator, text = line.partition(": ")
                if (not separator or not role or " " in role or len(role) > 24 or not role.isalpha()
                        or not alphabet.fullmatch(role) or not text or not alphabet.fullmatch(text)
                        or text != text.strip() or unicodedata.normalize("NFC", line) != line):
                    raise ValueError("Use reviewed dialogue without links, contacts, quotes or attribution")
        return self


def from_config(config):
    if KEY not in config:
        return None
    try:
        # JSON task storage and service JSON carry UUIDs as strings.
        return Profile.model_validate_json(json.dumps(config[KEY], ensure_ascii=False))
    except (SchemaError, TypeError, ValueError):
        raise failure("REVIEW_REQUIRED", "Review the complete fictional scenes before scheduling") from None


def failure(reason, message):
    return ValidationError(code=f"EDITORIAL_FICTION_{reason}", message=message)


def validate_create(body, config):
    profile = from_config(config)
    marker = body.editorial_fiction_contract
    if profile is None and marker is None:
        return
    if (profile is None or marker != VERSION or body.mode != "topic_scout" or body.content_item_id
            or not body.schedule_cron or body.autonomy_mode != "guarded_auto_publish" or body.max_candidates_per_run != 1
            or config.get("prepare_original_editorial") is not True or config.get("search_image_mode") != "generate"
            or any(config.get(key) for key in ("seed_urls", "require_source_approval", "materials", "editorial_photo"))):
        raise failure("REVIEW_REQUIRED", "Use the reviewed, source-free, single-image editorial schedule")
    from postbridge.services.editorial_media import EditorialMediaConsent, STRATEGY
    try:
        EditorialMediaConsent.model_validate(config.get(STRATEGY))
    except SchemaError:
        raise failure("REVIEW_REQUIRED", "Review one exact bridge for the fictional scenes") from None
    config[KEY] = profile.model_dump(mode="json", exclude_none=True)


def profile_for(task):
    return from_config(_load_json(task.task_config_json))


def review_hash(task, profile):
    config = _load_json(task.task_config_json)
    return fingerprint([task.tenant_id, task.id, task.channel_id, task.created_by, task.mode, task.content_item_id,
        task.schedule_cron, task.timezone, task.autonomy_mode, task.max_candidates_per_run,
        config, profile.model_dump(mode="json")])


def readback(task):
    if profile := profile_for(task):
        return {"fiction_review_hash": review_hash(task, profile)}
    return {}


def render(profile, scene):
    return f"{LABELS[profile.locale]}\n\n{scene.title}\n\n{scene.body}"


def body_key(scene):
    return fingerprint_text(scene.body)


def exact_scene_hash(scene):
    return fingerprint(scene.model_dump(mode="json"))


def _used_body_keys(db, task, exclude_content_ids=()):
    # The reviewed scene body is stored separately so label/title changes and different scene
    # IDs cannot let the same dialogue through on this source channel.
    previous = db.scalars(select(ReadyReleaseOrm).join(buffer.ReadyReleaseBufferOrm).where(
        buffer.ReadyReleaseBufferOrm.tenant_id == task.tenant_id,
        buffer.ReadyReleaseBufferOrm.channel_id == task.channel_id,
        ReadyReleaseOrm.issue["production_receipt"]["fiction"]["scene_body_key"].as_string().is_not(None),
    ))
    return {receipt["fiction"]["scene_body_key"] for item in previous
            if (receipt := item.issue["production_receipt"]).get("content_item_id") not in exclude_content_ids}


def _unresolved_index_keys(db, task):
    receipts = db.scalars(select(ReadyReleaseOrm).join(buffer.ReadyReleaseBufferOrm).where(
        buffer.ReadyReleaseBufferOrm.tenant_id == task.tenant_id,
        buffer.ReadyReleaseBufferOrm.channel_id == task.channel_id,
        ReadyReleaseOrm.issue["production_receipt"]["fiction_index"]["state"].as_string() == "pending",
    ))
    return {key for item in receipts for key in item.issue["production_receipt"]["fiction_index"]["body_keys"]}


def _pick(db, task, profile, history):
    used = _used_body_keys(db, task)
    unresolved = _unresolved_index_keys(db, task)
    indexable = []
    missing_image = waiting_for_receipt = False
    for scene in profile.scenes:
        if body_key(scene) in used:
            continue
        topic = Topic(scene.title, render(profile, scene))
        decision = history.compare(topic)["decision"]
        if decision == "repeat":
            continue
        if not scene.media_asset_id:
            missing_image = True
            continue
        if decision == "fresh":
            return scene, []
        if body_key(scene) in unresolved:
            waiting_for_receipt = True
            continue
        if len(indexable) < INDEX_BATCH_SCENES and all(body_key(other) != body_key(scene) for other, _ in indexable):
            indexable.append((scene, topic))
    if indexable:
        return None, indexable
    if waiting_for_receipt:
        raise failure("INDEX_PENDING", "Wait for the existing novelty index")
    if missing_image:
        raise failure("IMAGE_REVIEW_REQUIRED", "Review one managed still for the exact scene")
    raise failure("EXHAUSTED", "No unused reviewed scene is available")


def checked_asset(db, task, scene):
    asset = db.get(MediaAssetOrm, str(scene.media_asset_id), populate_existing=True) if scene.media_asset_id else None
    if (not asset or asset.tenant_id != task.tenant_id or asset.content_type not in {"image/jpeg", "image/png"}
            or not 0 < asset.byte_size <= 10 * 1024 * 1024):
        raise failure("IMAGE_REVIEW_REQUIRED", "Review one managed still for the exact scene")
    try:
        data = read_media_object(asset.object_key, max_bytes=asset.byte_size)
    except (RuntimeError, ValueError, OSError, BotoCoreError, ClientError):
        raise failure("IMAGE_REVIEW_REQUIRED", "The reviewed still is unavailable") from None
    signature = b"\xff\xd8\xff" if asset.content_type == "image/jpeg" else b"\x89PNG\r\n\x1a\n"
    if len(data) != asset.byte_size or not data.startswith(signature) or sha256(data).hexdigest() != scene.media_sha256:
        raise failure("IMAGE_REVIEW_REQUIRED", "The reviewed still bytes have changed")
    return asset


def current_scene(db, task, row, item, content):
    profile = profile_for(task)
    receipt = item.issue["production_receipt"]
    snapshot = receipt.get("fiction")
    if profile is None and snapshot is None:
        return None
    if (profile is None or not snapshot or row is None
            or row.settings.get("expected_fiction_review_hash") != review_hash(task, profile)
            or snapshot["review_hash"] != row.settings["expected_fiction_review_hash"]):
        raise failure("REVIEW_REQUIRED", "The reviewed fiction profile has changed")
    scene = next((scene for scene in profile.scenes if scene.id == snapshot["scene_id"]), None)
    if (not scene or exact_scene_hash(scene) != snapshot["scene_hash"] or not content
            or content.tenant_id != task.tenant_id or content.id != receipt.get("content_item_id")
            or content.title != scene.title or content.body_markdown != render(profile, scene)):
        raise failure("REVIEW_REQUIRED", "The approved scene or draft has changed")
    asset = checked_asset(db, task, scene)
    if (str(asset.id) != snapshot["asset_id"] or scene.media_sha256 != snapshot["asset_hash"]
            or content.media_url != managed_media_url(asset.id, asset.object_key)):
        raise failure("IMAGE_REVIEW_REQUIRED", "The reviewed image has changed")
    history = TopicHistory(db, task.tenant_id, task.channel_id, exclude_content_ids=(content.id,))
    if (body_key(scene) in _used_body_keys(db, task, (content.id,))
            or history.compare(Topic(scene.title, render(profile, scene)))["decision"] != "fresh"):
        raise failure("REVIEW_REQUIRED", "The scene no longer passes current novelty checks")
    return scene


def _index_slot(task, item):
    from postbridge.services.editorial_album_index import _stamp

    return {"tenant_id": task.tenant_id, "task_id": task.id, "channel_id": task.channel_id,
            "actor_id": task.created_by, "slot_at_ms": _stamp(task.next_run_at), "policy_hash": item.policy_hash,
            "fiction_release_id": item.id}


def verify_index_scope(db, task, run, slot):
    from postbridge.services.prepared_editorial_stock import matches_slot, scheduled_for

    item = db.get(ReadyReleaseOrm, slot["fiction_release_id"], populate_existing=True)
    row = buffer._buffer(db, task) if task and task.status == "active" else None
    if (not row or not item or item.task_id != task.id or item.status != "preparing" or not run
            or run.agent_task_id != task.id or run.channel_id != task.channel_id or run.graph_name != KEY
            or run.trigger_type != "scheduled" or run.status != "running"
            or item.issue["production_receipt"].get("run_id") != run.id
            or not task.next_run_at or not matches_slot(item, scheduled_for(task))
            or task.next_run_at.replace(tzinfo=task.next_run_at.tzinfo or UTC) <= datetime.now(UTC)
            or _index_slot(task, item) != slot or buffer._policy(task, row) != item.policy_hash):
        raise OccurrenceStopped()
    profile = profile_for(task)
    if not profile or row.settings.get("expected_fiction_review_hash") != review_hash(task, profile):
        raise OccurrenceStopped()


def _open_run(db, task):
    run = create_agent_run(db, tenant_id=task.tenant_id, channel_id=task.channel_id, graph_name=KEY,
        trigger_type="scheduled", user_request=None, topic_definition=None, agent_task_id=task.id,
        content_item_id=None, model=None, provider_type=None)
    mark_run_started(db, run)
    return run


def _check_guardrail(db, task):
    policy, resolution = resolve_agent_policy(db, tenant_id=task.tenant_id, channel_id=task.channel_id, mode=task.autonomy_mode)
    _, workspace_resolution = resolve_agent_workspace_policy(db, tenant_id=task.tenant_id, channel_id=task.channel_id)
    # This function is reached after exact owner approval, never for model-authored text.
    guard = evaluate_policy_guardrails(policy, scores={}, risk_flags=["no_sources"])
    if policy.requires_review or not policy.auto_dispatch or any(
            reason != "blocked_risk_flag:no_sources" for reason in guard["reasons"]):
        raise failure("REVIEW_REQUIRED", "The current publication policy requires review")
    return fingerprint([resolution, workspace_resolution])


def prepare_occurrence(db, task, item):
    """Reuse the ordinary durable claim and the Hosted index expense/receipt path."""
    from postbridge.services import editorial_album_index

    row = buffer._buffer(db, task)
    run = None
    try:
        profile = profile_for(task)
        if not profile or row.settings.get("expected_fiction_review_hash") != review_hash(task, profile):
            raise failure("REVIEW_REQUIRED", "Confirm the current complete set of fictional scenes")
        lock_channel(db, task.tenant_id, task.channel_id)
        policy_hash = _check_guardrail(db, task)
        history = TopicHistory(db, task.tenant_id, task.channel_id)
        scene, pending = _pick(db, task, profile, history)
        if pending:
            # The existing album helper authorizes actor, expiry and scope both before and
            # after I/O. It submits one expense keyed by the original occurrence and reads
            # only that batch when its acknowledgement is ambiguous.
            for candidate, _ in pending:
                checked_asset(db, task, candidate)
            run = _open_run(db, task)
            intent = {"state": "pending", "body_keys": [body_key(candidate) for candidate, _ in pending]}
            item.issue = {"production_receipt": {"kind": "editorial", "run_id": run.id, "fiction_index": intent}}
            slot = _index_slot(task, item)
            _, code = editorial_album_index.measure(db, run.id, slot, [({}, topic) for _, topic in pending], history)
            if code in {None, "MATERIAL_TOPIC_INDEX_BUDGET_DENIED", "MATERIAL_TOPIC_INDEX_UNCLAIMED"}:
                item.issue = {"production_receipt": {**item.issue["production_receipt"],
                    "fiction_index": {**intent, "state": "settled"}}}
            if _check_guardrail(db, task) != policy_hash:
                raise failure("REVIEW_REQUIRED", "The publication policy changed during indexing")
            scene, still_pending = _pick(db, task, profile, TopicHistory(db, task.tenant_id, task.channel_id))
            if still_pending:
                raise failure("INDEX_PENDING", "Wait for the existing novelty index")
        asset = checked_asset(db, task, scene)
        with db.begin_nested():
            return _materialize(db, task, item, row, profile, scene, asset, policy_hash, run)
    except ValidationError as exc:
        receipt = item.issue["production_receipt"]
        item.issue = {"production_receipt": {**receipt, "diagnostic": exc.code}}
        if run is not None:
            mark_run_failed(db, run, error_code=exc.code, error_message="The reviewed fiction issue stopped")
        buffer._update_status(db, row, exc.code, stage="approval", attempts=0,
                              slots_missing=1, now=datetime.now(UTC))
        return {"diagnostic": exc.code}


def _materialize(db, task, item, row, profile, scene, asset, policy_hash, run):
    from postbridge.services.prepared_editorial_stock import draft_hash

    url = managed_media_url(asset.id, asset.object_key)
    content = ContentItemOrm(id=str(uuid4()), tenant_id=task.tenant_id, author_user_id=task.created_by,
        source_type=SOURCE_TYPE, title=scene.title, body_markdown=render(profile, scene),
        media_url=url, media_urls=[url], status="draft")
    db.add(content)
    db.flush()
    run = run or _open_run(db, task)
    run.topic_definition, run.content_item_id = scene.title, content.id
    item.material = {**item.material, "asset_ids": [str(asset.id)]}
    item.issue = {"production_receipt": {"kind": "editorial", "run_id": run.id, "content_item_id": content.id,
        "fiction_release_id": item.id, "editorial_policy_hash": policy_hash, "draft_hash": draft_hash(content),
        "fiction": {"scene_id": scene.id, "scene_hash": exact_scene_hash(scene), "scene_body_key": body_key(scene),
            "review_hash": row.settings["expected_fiction_review_hash"], "asset_id": str(asset.id), "asset_hash": scene.media_sha256}}}
    mark_run_completed(db, run, trace=[], result={}, review_created=False, update_schedule=False)
    return {"agent_run_id": run.id, "content_item_id": content.id, "status": "completed"}
