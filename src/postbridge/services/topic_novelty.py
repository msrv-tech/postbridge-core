"""Channel-scoped topic decisions for autonomous material preparation."""

from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
import json
import math

from sqlalchemy import and_, or_, select

from postbridge.agent.embeddings import _resolve_embedding_provider
from postbridge.agent.tools import (
    HIGH_CONFIDENCE_DUPLICATE_SIMILARITY, canonical_source_hash, fingerprint_text, summarize_dedup,
)
from postbridge.agent.vector_store import cosine_similarity
from postbridge.domain.errors import ConfigurationError, ValidationError
from postbridge.integrations.material_catalog import normalize_text
from postbridge.models.domain import (
    AgentRunOrm, AgentTaskOrm, ChannelOrm, ContentCandidateOrm, ContentEmbeddingOrm, ContentItemOrm, MaterialSelectionOrm,
    MaterialSelectionUseOrm, PublicationPlanOrm, PublicationTargetOrm, VideoAgentExecutionOrm, VideoBatchItemOrm,
    VideoBatchOrm, VideoPostDraftOrm, VideoPublicationApprovalOrm, VideoRevisionOrm,
)
from postbridge.models.ready_release import ReadyReleaseBufferOrm, ReadyReleaseOrm
from postbridge.services.postbridge_workspace_content import _load_extra


INDEX_PENDING = "READY_BUFFER_TOPIC_INDEX_PENDING"
TOPIC_INDEX_KIND = "material_topic"


def exact_text_digest(text):
    return sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Topic:
    headline: str
    body: str = ""
    place: str = ""
    year: int | None = None
    urls: tuple[str, ...] = ()
    summary: str = ""
    object_id: str | None = None

    @property
    def embedding_text(self):
        return _embedding_text(self.headline, self.body, self.summary)


def selection_topic(snapshot):
    subject = snapshot.get("subject") or {}
    return Topic(snapshot["topic"], place=snapshot.get("place") or "", year=snapshot.get("year"),
                 urls=tuple(frame["record_url"] for frame in snapshot["frames"] if frame.get("record_url")),
                 object_id=subject.get("id"))


def lock_channel(db, tenant_id, channel_id):
    channel = db.scalar(select(ChannelOrm.id).where(ChannelOrm.tenant_id == tenant_id, ChannelOrm.id == channel_id)
                        .with_for_update())
    if not channel:
        raise ValidationError(code="MATERIAL_SOURCE_INVALID", message="The source channel is unavailable")


def _channel_content(db, tenant_id, channel_id):
    target_origin = select(PublicationPlanOrm.id).join(PublicationTargetOrm,
        PublicationTargetOrm.publication_plan_id == PublicationPlanOrm.id).where(
        PublicationPlanOrm.tenant_id == tenant_id, PublicationPlanOrm.content_item_id == ContentItemOrm.id,
        PublicationTargetOrm.tenant_id == tenant_id, PublicationTargetOrm.channel_id == channel_id,
        or_(PublicationTargetOrm.status == "published",
            and_(PublicationPlanOrm.status == "scheduled", PublicationTargetOrm.status.in_(("pending", "processing", "publishing")))),
    ).exists()
    run_origin = select(AgentRunOrm.id).where(AgentRunOrm.tenant_id == tenant_id, AgentRunOrm.channel_id == channel_id,
        AgentRunOrm.content_item_id == ContentItemOrm.id, AgentRunOrm.status.in_(("awaiting_review", "completed"))).exists()
    draft_origin = select(AgentTaskOrm.id).where(AgentTaskOrm.tenant_id == tenant_id, AgentTaskOrm.channel_id == channel_id,
        AgentTaskOrm.status == "active", AgentTaskOrm.content_item_id == ContentItemOrm.id,
        AgentTaskOrm.schedule_cron.is_not(None)).exists()
    video_origin = select(VideoPostDraftOrm.id).join(VideoPublicationApprovalOrm,
        VideoPublicationApprovalOrm.post_draft_id == VideoPostDraftOrm.id).join(AgentRunOrm,
        AgentRunOrm.id == VideoPublicationApprovalOrm.auto_agent_run_id).where(
        VideoPostDraftOrm.tenant_id == tenant_id, VideoPostDraftOrm.content_item_id == ContentItemOrm.id,
        VideoPublicationApprovalOrm.tenant_id == tenant_id, AgentRunOrm.tenant_id == tenant_id,
        AgentRunOrm.channel_id == channel_id).exists()
    direct_video_draft = select(VideoPostDraftOrm.id).join(VideoRevisionOrm, VideoRevisionOrm.id == VideoPostDraftOrm.revision_id).join(
        VideoAgentExecutionOrm, and_(VideoAgentExecutionOrm.project_id == VideoRevisionOrm.project_id,
            VideoAgentExecutionOrm.input_snapshot["video"]["request_key"].as_string() == VideoRevisionOrm.request_key)).join(
        AgentRunOrm, AgentRunOrm.id == VideoAgentExecutionOrm.id).where(
        VideoPostDraftOrm.tenant_id == tenant_id, VideoPostDraftOrm.content_item_id == ContentItemOrm.id,
        VideoAgentExecutionOrm.tenant_id == tenant_id, AgentRunOrm.tenant_id == tenant_id,
        AgentRunOrm.channel_id == channel_id, AgentRunOrm.status.in_(("awaiting_review", "completed"))).exists()
    batch_video_draft = select(VideoPostDraftOrm.id).join(VideoBatchItemOrm,
        VideoBatchItemOrm.revision_id == VideoPostDraftOrm.revision_id).join(VideoBatchOrm,
        VideoBatchOrm.id == VideoBatchItemOrm.batch_id).join(AgentRunOrm,
        AgentRunOrm.id == VideoBatchOrm.policy_json["agent_run_id"].as_string()).where(
        VideoPostDraftOrm.tenant_id == tenant_id, VideoPostDraftOrm.content_item_id == ContentItemOrm.id,
        VideoBatchOrm.tenant_id == tenant_id, VideoBatchItemOrm.status == "succeeded", AgentRunOrm.tenant_id == tenant_id,
        AgentRunOrm.channel_id == channel_id).exists()
    # Older workspace posts store their source in structured content. Verify the parsed value
    # after the SQL prefilter so strings in summaries cannot establish channel ownership.
    workspace_origin = and_(ContentItemOrm.body_structured_json.contains('"live_sync_source_core_channel_id"'),
                            ContentItemOrm.body_structured_json.contains(channel_id, autoescape=True))
    ready_editorial_origin = select(ReadyReleaseOrm.id).join(ReadyReleaseBufferOrm,
        ReadyReleaseBufferOrm.task_id == ReadyReleaseOrm.task_id).where(
        ReadyReleaseBufferOrm.tenant_id == tenant_id, ReadyReleaseBufferOrm.channel_id == channel_id,
        ReadyReleaseOrm.material["managed_output"].as_boolean().is_(True),
        ReadyReleaseOrm.status.in_(("ready", "claimed")),
        ReadyReleaseOrm.issue["production_receipt"]["content_item_id"].as_string() == ContentItemOrm.id).exists()
    linked_origin = or_(target_origin, run_origin, draft_origin, video_origin, direct_video_draft, batch_video_draft,
                        ready_editorial_origin)
    rows = db.execute(select(ContentItemOrm, linked_origin).where(
        ContentItemOrm.tenant_id == tenant_id, ContentItemOrm.status.in_(("draft", "published")),
        or_(linked_origin, workspace_origin)))
    for content, linked in rows:
        extra = _load_extra(content.body_structured_json)
        if linked or (extra.get("live_sync_source_core_channel_id") == channel_id and
                       (content.status == "published" or extra.get("scheduled_publish_at"))):
            yield content


def _channel_material(db, tenant_id, channel_id, *, include_ordinary=False, source_task_id=None):
    release = select(ReadyReleaseOrm.id).join(ReadyReleaseBufferOrm,
        ReadyReleaseBufferOrm.task_id == ReadyReleaseOrm.task_id).where(
        ReadyReleaseBufferOrm.tenant_id == tenant_id, ReadyReleaseBufferOrm.channel_id == channel_id,
        ReadyReleaseOrm.material["evidence_id"].as_string() == MaterialSelectionOrm.id)
    consumed = select(MaterialSelectionUseOrm.selection_id).join(AgentRunOrm,
        AgentRunOrm.id == MaterialSelectionUseOrm.run_id).where(
        MaterialSelectionUseOrm.selection_id == MaterialSelectionOrm.id,
        AgentRunOrm.tenant_id == tenant_id, AgentRunOrm.channel_id == channel_id,
        AgentRunOrm.status.in_(("queued", "running", "awaiting_review", "completed"))).exists()
    current_buffer = select(ReadyReleaseBufferOrm.task_id).join(AgentTaskOrm,
        AgentTaskOrm.id == ReadyReleaseBufferOrm.task_id).where(
        ReadyReleaseBufferOrm.tenant_id == tenant_id, ReadyReleaseBufferOrm.channel_id == channel_id,
        ReadyReleaseBufferOrm.task_id == MaterialSelectionOrm.snapshot["buffer_search"]["task_id"].as_string(),
        ReadyReleaseBufferOrm.policy_epoch == MaterialSelectionOrm.snapshot["topic_novelty"]["policy_epoch"].as_string(),
        ReadyReleaseBufferOrm.active.is_(True), AgentTaskOrm.status == "active").exists()
    reservation = and_(current_buffer, ~release.exists())
    active_release = release.where(or_(ReadyReleaseOrm.status.in_(("preparing", "ready", "claimed")),
        and_(ReadyReleaseOrm.status == "materials_ready", ReadyReleaseBufferOrm.active.is_(True)))).exists()
    ordinary_probe = select(AgentRunOrm.id).join(AgentTaskOrm, AgentTaskOrm.id == AgentRunOrm.agent_task_id).where(
        AgentRunOrm.id == MaterialSelectionOrm.id, AgentRunOrm.tenant_id == tenant_id,
        AgentRunOrm.channel_id == channel_id, AgentRunOrm.graph_name == "material_selection",
        AgentRunOrm.status == "completed", AgentTaskOrm.tenant_id == tenant_id,
        AgentTaskOrm.channel_id == channel_id, AgentTaskOrm.status == "active",
        MaterialSelectionOrm.snapshot["topic_novelty"]["channel_id"].as_string() == channel_id,
        MaterialSelectionOrm.snapshot["buffer_search"]["task_id"].as_string().is_(None)).exists()
    if include_ordinary:
        # File history includes prepared legacy selections even if a schedule was replaced or archived.
        # Across tasks, buffer entries must still be reserved or used. Preserve each task's own
        # previous selections on this channel so it cannot rediscover an already exhausted edition.
        own_task = MaterialSelectionOrm.source_task_id == source_task_id
        ordinary_probe = select(AgentRunOrm.id).where(
            AgentRunOrm.id == MaterialSelectionOrm.id, AgentRunOrm.tenant_id == tenant_id,
            AgentRunOrm.channel_id == channel_id, AgentRunOrm.graph_name == "material_selection",
            AgentRunOrm.status == "completed",
            or_(MaterialSelectionOrm.snapshot["buffer_search"]["task_id"].as_string().is_(None), own_task)).exists()
    return db.scalars(select(MaterialSelectionOrm).where(MaterialSelectionOrm.tenant_id == tenant_id,
        or_(active_release, reservation, consumed, ordinary_probe)))


def _embedding_text(headline, body, summary=None):
    return "\n".join(part for part in (headline, body, summary) if part).strip()


def _stored_vector(row):
    try:
        data = json.loads(row.vector_json)
    except (ValueError, TypeError):
        return []
    return _usable_vector(data)


def _usable_vector(data):
    if not isinstance(data, list):
        return []
    try:
        if not all(type(v) in {int, float} and math.isfinite(v) for v in data):
            return []
        norm = math.hypot(*data)
    except OverflowError:
        return []
    return [value / norm for value in data] if norm and math.isfinite(norm) else []


class TopicHistory:
    def __init__(self, db, tenant_id, channel_id, *, exclude_selection=None, exclude_content_ids=()):
        self.db = db
        self.tenant_id = tenant_id
        self.channel_id = channel_id
        self.scope = (ContentEmbeddingOrm.tenant_id == tenant_id, ContentEmbeddingOrm.channel_id == channel_id)
        self.entries = []
        self.embedding_fingerprints = {}
        self.proposal_fingerprints = {}
        self.material_fingerprints = {}
        self.texts = {}
        for content in _channel_content(db, tenant_id, channel_id):
            if content.id in exclude_content_ids:
                continue
            extra = _load_extra(content.body_structured_json)
            url = extra.get("material_record_url") or extra.get("link_url")
            topic = Topic(content.title or "", content.body_markdown or "", urls=(url,) if url else (),
                          object_id=extra.get("material_object_id"))
            self.entries.append(("content_item", content.id, topic))
            key = ("content_item", content.id)
            self.texts[key] = topic.embedding_text
            self.embedding_fingerprints[key] = fingerprint_text(self.texts[key])
        for row in db.scalars(select(ContentCandidateOrm).where(ContentCandidateOrm.tenant_id == tenant_id,
                ContentCandidateOrm.channel_id == channel_id, ContentCandidateOrm.status.in_(("proposed", "approved", "converted")))):
            text = _embedding_text(row.headline, row.body_markdown, row.summary)
            self.proposal_fingerprints[row.id] = fingerprint_text(text)
            if row.status != "proposed":
                self.entries.append(("candidate", row.id, Topic(row.headline or row.topic or "", row.body_markdown or "")))
                key = ("candidate", row.id)
                self.texts[key] = text
                self.embedding_fingerprints[key] = self.proposal_fingerprints[row.id]
        for selection in _channel_material(db, tenant_id, channel_id):
            if selection.id != exclude_selection:
                topic = selection_topic(selection.snapshot)
                self.entries.append(("material_selection", selection.id, topic))
                self.texts["material_selection", selection.id] = topic.embedding_text
                self.material_fingerprints[selection.id] = fingerprint_text(topic.headline)

    def compare(self, topic, *, measured_embedding=None):
        return self._compare(topic, measured_embedding=measured_embedding)

    def index_plan(self, topic):
        missing = []
        decision = self._compare(topic, missing=missing)
        return decision, missing[0] if missing else None

    @staticmethod
    def _comparable(topic, prior):
        return not (
            (topic.year and prior.year and topic.year != prior.year)
            or (topic.place and prior.place and normalize_text(topic.place) != normalize_text(prior.place))
        )

    def eligible_index_texts(self, topic):
        return {exact_text_digest(text): text for kind, entity_id, prior in self.entries
                if self._comparable(topic, prior) and (text := self.texts[kind, entity_id])}

    def _compare(self, topic, *, measured_embedding=None, missing=None):
        # Check actual source anchors and topic wording before consulting local embeddings.
        anchors = self._anchors(topic.urls)
        compatible = set()
        for kind, entity_id, prior in self.entries:
            if topic.object_id and topic.object_id == prior.object_id:
                return {"decision": "repeat", "reason": "catalogue_object", "matched_kind": kind, "matched_id": entity_id}
            if anchors.intersection(self._anchors(prior.urls)):
                return {"decision": "repeat", "reason": "source_fingerprint", "matched_kind": kind, "matched_id": entity_id}
            if topic.object_id:
                continue
            if not self._comparable(topic, prior):
                continue
            compatible.add((kind, entity_id))
            _, repeats = summarize_dedup([{"title": prior.headline, "body_markdown": prior.body}],
                                          topic=None, headline=topic.headline)
            if repeats:
                return {"decision": "repeat", "reason": "headline_or_topic_fingerprint",
                        "matched_kind": kind, "matched_id": entity_id}
        if topic.object_id:
            return {"decision": "fresh", "reason": "new_catalogue_object", "semantic_checked": False}
        return self._semantic(topic, compatible, measured_embedding=measured_embedding, missing=missing)

    @staticmethod
    def _anchors(urls):
        return {key for url in urls if isinstance(url, str)
                and (key := canonical_source_hash(source_url=url, title=None, body_markdown=None))}

    def _semantic(self, topic, compatible, *, measured_embedding=None, missing=None):
        if not compatible:
            return {"decision": "fresh", "reason": "no_comparable_history", "semantic_checked": False}
        query = fingerprint_text(topic.embedding_text)
        if not query:
            return self._pending("topic_fingerprint_unavailable", len(compatible))
        try:
            # Resolve the current index model without calling its provider.
            _, model = _resolve_embedding_provider(self.db, tenant_id=self.tenant_id)
        except ConfigurationError:
            return self._pending("embedding_model_unavailable", len(compatible))
        scope = (*self.scope, ContentEmbeddingOrm.model_name == model)
        vectors = {}
        if measured_embedding and measured_embedding[0] == model:
            vector = _usable_vector(measured_embedding[1])
            if vector:
                vectors[len(vector)] = vector
        exact_query = exact_text_digest(topic.embedding_text)
        if not vectors:
            cached = self.db.scalars(select(ContentEmbeddingOrm).where(
                *scope, or_(ContentEmbeddingOrm.text_hash == query[:128],
                            and_(ContentEmbeddingOrm.entity_type == TOPIC_INDEX_KIND,
                                 ContentEmbeddingOrm.text_hash == exact_query))).order_by(ContentEmbeddingOrm.entity_id))
            for row in cached:
                if row.entity_type == TOPIC_INDEX_KIND:
                    valid = row.text_hash == exact_query
                else:
                    valid = self._current_fingerprint(row) == query
                if valid and (vector := _stored_vector(row)):
                    vectors.setdefault(len(vector), vector)
        if not vectors and missing is None:
            return self._pending("candidate_embedding_missing_or_stale", len(compatible))

        materials_by_text, exact_text_keys = defaultdict(set), defaultdict(set)
        for key in compatible:
            if key[0] == "material_selection":
                materials_by_text[self.material_fingerprints[key[1]]].add(key)
            if text := self.texts.get(key):
                exact_text_keys[exact_text_digest(text)].add(key)
        covered = {dimension: set() for dimension in vectors}
        history = select(ContentEmbeddingOrm).where(*scope).order_by(
            ContentEmbeddingOrm.entity_type, ContentEmbeddingOrm.entity_id)
        for row in self.db.scalars(history).yield_per(100):
            if row.entity_type == TOPIC_INDEX_KIND:
                keys = exact_text_keys.get(row.text_hash)
            else:
                current = self._current_fingerprint(row)
                if not current or row.text_hash != current[:128]:
                    continue
                keys = ({(row.entity_type, row.entity_id)} & compatible) | materials_by_text.get(current, set())
            if not keys or not (other := _stored_vector(row)):
                continue
            dimension = len(other)
            if not vectors and missing is not None:
                covered.setdefault(dimension, set()).update(keys)
            elif (vector := vectors.get(dimension)) is not None:
                covered[dimension].update(keys)
                score = cosine_similarity(vector, other)
                if score >= HIGH_CONFIDENCE_DUPLICATE_SIMILARITY:
                    kind, entity_id = min(keys)
                    return {"decision": "repeat", "reason": "semantic_embedding",
                            "matched_kind": kind, "matched_id": entity_id, "score": round(score, 4)}

        comparable_keys = max(covered.values(), default=set(), key=len)
        if not vectors:
            result = self._pending("candidate_embedding_missing_or_stale", len(compatible))
        elif comparable_keys == compatible:
            return {"decision": "fresh", "reason": "no_semantic_match", "semantic_checked": True}
        else:
            result = self._pending("history_embedding_missing_or_stale", len(compatible - comparable_keys))
        if missing is not None:
            texts = [] if vectors else [topic.embedding_text]
            texts.extend(self.texts[key] for key in sorted(compatible - comparable_keys) if self.texts.get(key))
            missing.append((model, tuple(dict.fromkeys(texts))))
        return result

    @staticmethod
    def _pending(reason, missing):
        return {"decision": "pending", "reason": reason, "unchecked_history": missing, "semantic_checked": False}

    def _current_fingerprint(self, row):
        if row.entity_type == "candidate":
            return self.proposal_fingerprints.get(row.entity_id)
        return self.embedding_fingerprints.get((row.entity_type, row.entity_id))
