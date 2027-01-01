"""Review a managed editorial draft for one existing prepared release."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from typing import Literal

from postbridge.domain.models import PostPayload
from postbridge.integrations.media_download import media_urls, read_article_media
from postbridge.models.domain import AgentRunOrm, ContentItemOrm, PublicationPlanOrm
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.services import editorial_media, managed_output_policy as policy_runtime, ready_release_buffer as buffer
from postbridge.services.managed_policy_contract import StageProof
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
    expected_policy_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    producer_artifact_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    policy_preparation: StageProof | None = None

    @model_validator(mode="after")
    def exclusive_approvals(self):
        if self.policy_preparation and (self.producer_artifact_sha256 or not self.expected_policy_hash):
            raise ValueError("Choose exactly one producer authorization and its current policy")
        return self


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
    from postbridge.services.prepared_editorial_stock import draft_hash, withdrawal_for_slot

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
    withdrawal = withdrawal_for_slot(db, task.tenant_id, task.id, item.material["scheduled_for"])
    if withdrawal and (withdrawal["actor_user_id"] != task.created_by
                       or (content.title, locale.locale) != (withdrawal["replacement_title"], withdrawal["language"])
                       or sha256(post.text.encode("utf-8")).hexdigest() != withdrawal["caption_sha256"]
                       or [output["sha256"] for output in outputs] != [withdrawal["file_sha256"]]):
        raise buffer._error("ISSUE_CHANGED", "The replacement differs from the authorized caption or image")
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
    response = {"run_id": item.id, "release_id": item.id, "state": state,
                "review_hash": issue["review_hash"], "decision": issue.get("decision"),
                "output_set": issue["candidate"]["managed_output"], "content_item_id": issue["candidate"]["content_item_id"]}
    if issue.get("decision") == policy_runtime.DECISION:
        proof = issue["production_receipt"]["policy_preparation"]
        response.update(proof_id=proof["proof_id"], proof_sha256=proof["proof_sha256"])
    return response


def producer_context(db, tenant, task_id, *, now=None):
    task = buffer._task(db, tenant, task_id, lock=False)
    row, policy = _current(db, task)
    if not policy.producer or policy.policy:
        raise buffer._error("CONSENT_REQUIRED", "No exact-review managed producer is approved for the schedule")
    due = utc(task.next_run_at)
    now = now or datetime.now(UTC)
    if not due - timedelta(minutes=row.settings["lead_minutes"]) <= now < due:
        raise buffer._error("DEADLINE_MISSED", "Choose the current preparation window")
    consent, _, _ = editorial_media._route(db, task)
    return {"tenant_id": tenant, "task_id": task.id, "actor_user_id": task.created_by, "bridge_id": consent.bridge_id,
            "policy_hash": buffer._policy(task, row), "scheduled_for": due.isoformat(),
            "min_images": policy.min_images, "max_images": policy.max_images,
            "producer": policy.producer.model_dump(mode="json", exclude_none=True)}


def _stage_context(db, tenant, task_id, body, *, now, lock):
    from postbridge.services.prepared_editorial_stock import occurrence

    task = buffer._task(db, tenant, task_id, lock=lock)
    row, policy = _current(db, task)
    if body.expected_policy_hash is not None and (
        policy.producer is None or body.expected_policy_hash != buffer._policy(task, row)
    ):
        raise buffer._error("POLICY_CHANGED", "The managed producer grant has changed")
    if task.created_by != body.actor_user_id:
        raise buffer._error("CONSENT_REQUIRED", "The current schedule owner is required")
    requested = body.scheduled_for.astimezone(UTC)
    _, slot_id = occurrence(db, tenant, task.id, requested.isoformat())
    candidate = {"kind": "editorial", KEY: True, "content_item_id": str(body.content_item_id),
                 "artifact_id": str(body.artifact_id), "release_id": slot_id}
    if body.producer_artifact_sha256 is not None:
        approval = getattr(policy.producer, "standing_approval", None)
        if (body.expected_policy_hash is None or approval is None
                or approval.scheduled_for != requested or approval.artifact_sha256 != body.producer_artifact_sha256):
            raise buffer._error("CONSENT_REQUIRED", "Confirm the exact producer output and its rights")
        candidate["producer_artifact_sha256"] = body.producer_artifact_sha256
    if policy.policy and not body.policy_preparation:
        raise buffer._error("CONSENT_REQUIRED", "Stage this occurrence through its verified producer proof")
    if body.policy_preparation:
        candidate["policy_preparation"] = body.policy_preparation.model_dump(mode="json")
    item = db.get(ReadyReleaseOrm, slot_id, populate_existing=True)
    if item is not None and item.policy_hash != buffer._policy(task, row):
        raise buffer._error("POLICY_CHANGED", "The preparation has another policy")
    if item is not None and item.material.get(KEY):
        if item.issue["production_receipt"] != candidate:
            raise buffer._error("ISSUE_CHANGED", "The slot already has a different prepared artifact")
        return task, row, policy, slot_id, item, candidate
    due = utc(task.next_run_at)
    if requested != due or not due - timedelta(minutes=row.settings["lead_minutes"]) <= now < due:
        raise buffer._error("DEADLINE_MISSED", "Choose the current preparation window")
    return task, row, policy, slot_id, item, candidate


def _index_standing_output(db, tenant, task_id, body, now, *, proof=None):
    from postbridge.services import managed_output_topic_index as index
    from postbridge.services.prepared_editorial_stock import draft_hash
    from postbridge.services.topic_novelty import exact_text_digest

    task, row, policy, _, item, candidate = _stage_context(db, tenant, task_id, body, now=now, lock=False)
    if item is not None and item.material.get(KEY):
        return
    window = body.scheduled_for.astimezone(UTC).isoformat()
    content, _ = _draft(db, task, str(body.content_item_id))
    history, topic = topic_context(db, task, content, window)
    decision = history.compare(topic)["decision"]
    if decision == "repeat":
        return
    if proof:
        frozen_input = SimpleNamespace(id=candidate["release_id"], task_id=task.id,
            policy_hash=buffer._policy(task, row), material={"scheduled_for": window},
            issue={"production_receipt": candidate, "policy_context": item.issue.get("policy_context") if item else None})
        frozen = _snapshot(db, task, frozen_input, verify_frames=True)
        scope = policy_runtime.check_proof(db, task, row, frozen_input, body, proof, frozen, now=now)
        policy_runtime.reserve_origins(db, task, frozen_input, proof)
        if decision == "pending" and (scope["limits"]["max_metered_actions_per_slot"] != 1
                                     or scope["limits"]["hard_max_gt_per_slot"] is not None):
            db.rollback()
            raise buffer._error("TOPIC_INDEX_PENDING", "No bounded topic index action is authorized for this slot")
        frozen_context = frozen_input.issue["policy_context"]
        db.rollback()
        task, row, policy, _, item, candidate = _stage_context(db, tenant, task_id, body, now=now, lock=True)
        if not item or item.issue.get("policy_context") != frozen_context:
            raise buffer._error("ISSUE_CHANGED", "The committed producer input changed before indexing")
        content, _ = _draft(db, task, str(body.content_item_id))
        if frozen["draft_hash"] != draft_hash(content):
            raise buffer._error("ISSUE_CHANGED", "The verified draft changed before indexing")
        index_binding = {"preparation": candidate["policy_preparation"], "content_item_id": content.id,
                         "draft_hash": frozen["draft_hash"]}
        if item.issue.get("policy_index") not in (None, index_binding):
            raise buffer._error("ISSUE_CHANGED", "The occurrence already has another verified index binding")
        item.issue = {**item.issue, "policy_index": index_binding}
        db.commit()

    policy_hash = buffer._policy(task, row)
    expected_draft = draft_hash(content)
    if decision == "fresh":
        # Fresh vectors cannot erase an outstanding or unknown result on this exact slot.
        prior = db.get(AgentRunOrm, index.operation_id(tenant, task_id, body.scheduled_for), populate_existing=True)
        if prior is None:
            return
    else:
        frozen_input = SimpleNamespace(task_id=task.id, policy_hash=policy_hash,
            material={"scheduled_for": window}, issue={"production_receipt": candidate})
        frozen = _snapshot(db, task, frozen_input, verify_frames=True)
        if proof is None:
            _assert_standing_output(db, frozen_input, policy, frozen)
        expected_draft = frozen["draft_hash"]

    request = index.ManagedTopicIndexRequest(actor_user_id=body.actor_user_id, content_item_id=body.content_item_id,
        scheduled_for=body.scheduled_for, expected_topic_sha256=exact_text_digest(topic.embedding_text),
        op="ensure" if decision == "pending" else "read")
    result = index.execute(db, tenant, task_id, request, expected_standing=(policy_hash, expected_draft))
    # Persist the index receipt before stage, including terminal UNKNOWN with no target.
    db.commit()
    if result["decision"] != "fresh" or result.get("code"):
        code = "TOPIC_REPEAT" if result["decision"] == "repeat" else "TOPIC_INDEX_PENDING"
        raise buffer._error(code, "Wait for a fresh editorial output")


def stage(db, tenant, task_id, body, *, now=None):
    from postbridge.services.prepared_editorial_stock import stage_or_observe

    proof = None
    if body.policy_preparation:
        proof = policy_runtime.proof_read(db, tenant, task_id, body, now=now or datetime.now(UTC))
    if body.producer_artifact_sha256 is not None or proof is not None:
        _index_standing_output(db, tenant, task_id, body, now or datetime.now(UTC), proof=proof)
    # Recheck the window and exact standing scope under the ordinary stage lock.
    now = now or datetime.now(UTC)
    task, row, policy, slot_id, item, candidate = _stage_context(db, tenant, task_id, body, now=now, lock=True)
    editorial_media._route(db, task)
    if item is not None and item.material.get(KEY):
        return _response(item)
    with db.begin_nested():
        stage_or_observe(db, task, row, now)
        item = db.get(ReadyReleaseOrm, slot_id, populate_existing=True)
        if not item or item.status != "preparing" or item.issue["production_receipt"] != {"kind": "editorial"}:
            raise buffer._error("ISSUE_CHANGED", "The slot already has a preparation")
        item.material = {**item.material, KEY: True}
        from postbridge.services.managed_recurring_input import STATE as RECURRING_INPUT_STATE

        metadata = {key: item.issue[key] for key in ("policy_context", "policy_index", "policy_input_arguments_sha256",
                    "policy_material_selection_id", RECURRING_INPUT_STATE) if proof and key in item.issue}
        item.issue = {**metadata, "production_receipt": candidate}
        frozen = _snapshot(db, task, item, verify_frames=True)
        item.material = {**item.material, "asset_ids": [entry["asset_id"] for entry in frozen[KEY]]}
        item.issue = {**item.issue, "candidate": frozen, "review_hash": fingerprint(frozen)}
        if body.producer_artifact_sha256 is None and proof is None:
            buffer._update_status(db, row, "READY_BUFFER_REVIEW_REQUIRED", stage="approval", attempts=0,
                                  slots_missing=1, now=now)
        else:
            origins = None
            if proof:
                policy_runtime.check_proof(db, task, row, item, body, proof, frozen, now=now)
                origins = policy_runtime.reserve_origins(db, task, item, proof)
            else:
                _assert_standing_output(db, item, policy, frozen)
            _require_fresh(db, task, frozen)
            item.status = "ready"
            item.issue = {**item.issue, "snapshot": frozen, "hash": fingerprint(frozen),
                          "decision": policy_runtime.DECISION if proof else "standing_approved"}
            if origins is not None:
                item.issue = {**item.issue, "policy_origins": origins}
            buffer._update_status(db, row, None, stage="approval", attempts=0, slots_missing=0, now=now)
    return _response(item)

def read_review(db, tenant, task_id, release_id):
    task = buffer._task(db, tenant, task_id, lock=False)
    return _response(_find(db, task, release_id))


def topic_context(db, task, content, scheduled_for):
    from postbridge.models.domain import AgentTaskOrm
    from postbridge.services.prepared_editorial_stock import withdrawal_for_slot
    from postbridge.services.topic_novelty import Topic, TopicHistory

    excluded = [content.id]
    withdrawal = withdrawal_for_slot(db, task.tenant_id, task.id, scheduled_for)
    if withdrawal and (draft_id := withdrawal["legacy_draft_id"]) and draft_id != content.id:
        draft = db.get(ContentItemOrm, draft_id, populate_existing=True)
        if (draft and draft.tenant_id == task.tenant_id and draft.author_user_id == task.created_by
                and draft.status == "draft" and not _load_extra(draft.body_structured_json).get("scheduled_publish_at")
                and not db.scalar(select(PublicationPlanOrm.id).where(
                    PublicationPlanOrm.tenant_id == task.tenant_id, PublicationPlanOrm.content_item_id == draft_id).limit(1))
                and not db.scalar(select(AgentTaskOrm.id).where(AgentTaskOrm.tenant_id == task.tenant_id,
                    AgentTaskOrm.content_item_id == draft_id, AgentTaskOrm.status == "active").limit(1))):
            excluded.append(draft_id)
    history = TopicHistory(db, task.tenant_id, task.channel_id, exclude_content_ids=excluded)
    return history, Topic(content.title or "", body=content.body_markdown or "")


def _require_fresh(db, task, snapshot):
    from postbridge.services.topic_novelty import lock_channel

    lock_channel(db, task.tenant_id, task.channel_id)
    content = db.get(ContentItemOrm, snapshot["content_item_id"], populate_existing=True)
    history, topic = topic_context(db, task, content, snapshot["scheduled_for"])
    novelty = history.compare(topic)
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


def _assert_standing_output(db, item, policy, snapshot):
    approval = getattr(policy.producer, "standing_approval", None)
    content = db.get(ContentItemOrm, snapshot["content_item_id"])
    if (approval is None or approval.scheduled_for != datetime.fromisoformat(item.material["scheduled_for"])
            or item.issue["production_receipt"].get("producer_artifact_sha256") != approval.artifact_sha256
            or content.title != approval.title or content.body_markdown != approval.caption
            or content.language != approval.language
            or [entry["sha256"] for entry in snapshot[KEY]] != approval.file_sha256):
        raise buffer._error("ISSUE_CHANGED", "The material is outside the exact owner approval")


def approved_snapshot(db, task, receipt, material, *, dispatch=False):
    item = _find(db, task, receipt["release_id"])
    decision = item.issue.get("decision")
    if item.material != material or item.issue["production_receipt"] != receipt or decision not in {"approved", "standing_approved", policy_runtime.DECISION}:
        raise buffer._error("ISSUE_CHANGED", "This exact output needs owner review")
    snapshot = _snapshot(db, task, item, allow_plan=dispatch)
    if fingerprint(snapshot) != item.issue["review_hash"]:
        raise buffer._error("ISSUE_CHANGED", "The reviewed draft or managed bytes changed")
    if decision == "standing_approved":
        from postbridge.services.managed_producer_hosted import authorize_delivery

        _, policy = _current(db, task, item)
        _assert_standing_output(db, item, policy, snapshot)
        authorize_delivery(task, item, snapshot)
    if decision == policy_runtime.DECISION:
        from postbridge.services.managed_producer_hosted import authorize_policy_slot

        row, _ = _current(db, task, item)
        policy_runtime.current(db, task, row)
        if not dispatch:
            authorize_policy_slot(task, item, snapshot)
    if not dispatch:
        _require_fresh(db, task, snapshot)
    return snapshot
