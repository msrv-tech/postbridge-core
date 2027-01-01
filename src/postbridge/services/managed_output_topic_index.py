"""One governed topic-index batch for the exact managed draft and occurrence."""

from datetime import UTC, datetime
from hashlib import sha256
import json
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from postbridge.agent.scheduling import next_run_at_from_cron
from postbridge.agent.storage import append_run_step
from postbridge.config import get_settings
from postbridge.domain.errors import PostbridgeError
from postbridge.integrations.material_mcp import OccurrenceStopped, compact
from postbridge.models.domain import AgentRunOrm
from postbridge.services import editorial_album_index as broker, editorial_media, managed_editorial_output as output
from postbridge.services import prepared_editorial_stock as stock, ready_release_buffer as buffer
from postbridge.services.material_topic_index import MAX_ENTRIES, MAX_TEXT_BYTES, _model, _select_digests, _vectors, store_vectors
from postbridge.services.topic_novelty import exact_text_digest, lock_channel
from postbridge.services.video_schedules import utc

GRAPH = "managed_output_topic_index"
EXTENDED_MODEL = "text-embedding-3-small"
EXTENDED_MAX_ENTRIES = 16
EXTENDED_MAX_TEXT_BYTES = 18_000
EXTENDED_DIMENSIONS = 1536


def _select_managed_digests(texts, model, count):
    if model == EXTENDED_MODEL and count > MAX_ENTRIES:
        return _select_digests(texts, max_entries=EXTENDED_MAX_ENTRIES, max_text_bytes=EXTENDED_MAX_TEXT_BYTES)
    return _select_digests(texts, max_text_bytes=MAX_TEXT_BYTES)


TERMINAL_CODES = {
    "MATERIAL_TOPIC_INDEX_OUTCOME_UNKNOWN",
    "MATERIAL_TOPIC_INDEX_BUDGET_DENIED",
    "MATERIAL_TOPIC_INDEX_RESULT_INVALID",
    "MATERIAL_TOPIC_INDEX_LIMIT",
}


class ManagedTopicIndexRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actor_user_id: str = Field(min_length=1, max_length=128)
    content_item_id: UUID
    scheduled_for: AwareDatetime
    expected_topic_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    op: Literal["preview", "ensure", "read"]


def _scope(db, task, body):
    now = datetime.now(UTC)
    row = buffer._buffer(db, task)
    if (get_settings().postbridge_app_mode != "saas" or not row or not stock.is_prepared(row)
            or not row.settings.get(output.KEY) or task.status not in {"paused", "active"}
            or task.created_by != body.actor_user_id or not task.schedule_cron):
        raise buffer._error("CONSENT_REQUIRED", "Choose a managed editorial schedule you own")
    policy = buffer.ManagedOutputPolicy.model_validate(row.settings[output.KEY])
    stock.validate_schedule(db, task, managed_output=policy, actor_verified=True, allow_paused=True)
    due = (next_run_at_from_cron(task.schedule_cron, base=now, timezone=task.timezone)
           if task.status == "paused" else task.next_run_at)
    if due is None or utc(due) != body.scheduled_for or utc(due) <= now:
        raise buffer._error("DEADLINE_MISSED", "Choose the current upcoming occurrence")
    slot_time = utc(due).isoformat()
    content, post = output._draft(db, task, str(body.content_item_id))
    if policy.disclosure_by_language:
        from postbridge.i18n.service import get_i18n

        locale = get_i18n().resolve_locale(explicit=content.language)
        label = policy.disclosure_by_language.get(locale.locale) if locale.source == "explicit" else None
        if not label or post.text.partition("\n")[0] != label:
            raise buffer._error("ISSUE_CHANGED", "Provide the complete caption with the configured disclosure")
    withdrawal = stock.withdrawal_for_slot(db, task.tenant_id, task.id, slot_time)
    if withdrawal and (withdrawal["actor_user_id"] != task.created_by
                       or content.title != withdrawal["replacement_title"]
                       or sha256(post.text.encode()).hexdigest() != withdrawal["caption_sha256"]):
        raise buffer._error("ISSUE_CHANGED", "The draft differs from the authorized replacement")
    history, topic = output.topic_context(db, task, content, slot_time)
    digest = exact_text_digest(topic.embedding_text)
    if not topic.embedding_text or digest != body.expected_topic_sha256:
        raise buffer._error("ISSUE_CHANGED", "Reload the exact draft headline and caption")
    scope = {
        "managed_topic_index": True, "tenant_id": task.tenant_id, "task_id": task.id,
        "channel_id": task.channel_id, "actor_id": task.created_by, "slot_at_ms": broker._stamp(due),
        "scheduled_for": slot_time, "policy_hash": buffer._policy(task, row),
        "content_item_id": content.id, "draft_hash": stock.draft_hash(content), "topic_sha256": digest,
    }
    if policy.policy:
        from postbridge.models.ready_release import ReadyReleaseOrm
        from postbridge.services import managed_output_policy
        from postbridge.services.managed_policy_contract import ProofRead

        consent, approved = managed_output_policy.current(db, task, row, now=now)
        _, release_id = stock.occurrence(db, task.tenant_id, task.id, slot_time)
        occurrence = db.get(ReadyReleaseOrm, release_id, populate_existing=True)
        binding = occurrence.issue.get("policy_index") if occurrence and occurrence.policy_hash == scope["policy_hash"] else None
        if body.op == "preview" and not binding:
            return scope, history, topic
        if (not binding or binding["content_item_id"] != content.id or binding["draft_hash"] != scope["draft_hash"]
                or binding["preparation"]["consent_id"] != str(consent.consent_id)
                or binding["preparation"]["policy_revision"] != consent.policy_revision):
            raise buffer._error("CONSENT_REQUIRED", "A current producer proof must authorize this topic index")
        limits = approved["limits"]
        scope["policy_metered"] = limits["max_metered_actions_per_slot"] == 1 and limits["hard_max_gt_per_slot"] is None
        scope["producer_policy"] = ProofRead(tenant_id=task.tenant_id, task_id=task.id,
            scheduled_for=due, policy_hash=scope["policy_hash"], consent_id=consent.consent_id,
            policy_revision=consent.policy_revision, release_id=release_id,
            proof_id=binding["preparation"]["proof_id"], proof_sha256=binding["preparation"]["proof_sha256"]).model_dump(mode="json")
    return scope, history, topic


def _current(db, run_id, scope, batch, *, lock):
    task = buffer._task(db, scope["tenant_id"], scope["task_id"], lock=lock)
    run = db.get(AgentRunOrm, run_id, populate_existing=True)
    if (not run or run.graph_name != GRAPH or run.status != "running" or run.tenant_id != task.tenant_id
            or run.agent_task_id != task.id or run.channel_id != scope["channel_id"]
            or batch["deadline_at_ms"] <= broker.now_ms()
            or _model(db, task.tenant_id) != batch["model"]):
        raise OccurrenceStopped("MATERIAL_PROBE_STALE")
    body = ManagedTopicIndexRequest(actor_user_id=scope["actor_id"], content_item_id=scope["content_item_id"],
        scheduled_for=scope["scheduled_for"], expected_topic_sha256=scope["topic_sha256"], op="read")
    try:
        current, history, topic = _scope(db, task, body)
    except PostbridgeError:
        raise OccurrenceStopped("MATERIAL_PROBE_STALE") from None
    if current != scope:
        raise OccurrenceStopped("MATERIAL_PROBE_STALE")
    return task, history, topic


def _entries(history, topic, batch):
    texts = history.eligible_index_texts(topic)
    texts[exact_text_digest(topic.embedding_text)] = topic.embedding_text
    if any(digest not in texts for digest in batch["digests"]):
        raise OccurrenceStopped("MATERIAL_PROBE_STALE")
    entries = [{"digest": digest, "text": texts[digest]} for digest in batch["digests"]]
    if _select_managed_digests((entry["text"] for entry in entries), batch["model"], len(entries)) != batch["digests"]:
        raise OccurrenceStopped("MATERIAL_PROBE_STALE")
    return entries


def context_entries(db, run_id, scope, batch):
    _, history, topic = _current(db, run_id, scope, batch, lock=False)
    return _entries(history, topic, batch)


def _response(decision, digest, *, run_id=None, code=None):
    value = {key: decision[key] for key in ("decision", "reason") if key in decision}
    value.update(semantic_checked=decision.get("semantic_checked", False), expected_topic_sha256=digest)
    if run_id:
        value["index_run_id"] = run_id
    if code:
        value["code"] = code
    return value


def _finish(db, step, run_id, *, count=0, code=None):
    now = datetime.now(UTC)
    step.status, step.completed_at = ("warning" if code else "ok"), now
    step.output_json = json.dumps({"result_count": count, "code": code})
    run = db.get(AgentRunOrm, run_id)
    run.status, run.completed_at, run.error_code = ("failed" if code else "completed"), now, code


def operation_id(tenant, task_id, scheduled_for):
    return str(uuid5(NAMESPACE_URL, compact([GRAPH, tenant, task_id, broker._stamp(scheduled_for)])))


def execute(db, tenant, task_id, body, *, expected_standing=None):
    task = buffer._task(db, tenant, task_id, lock=False)
    if task.created_by != body.actor_user_id:
        raise buffer._error("CONSENT_REQUIRED", "The current schedule owner is required")
    editorial_media._route(db, task, allow_paused=True)
    db.rollback()
    task = buffer._task(db, tenant, task_id, lock=body.op != "preview")
    scope, history, topic = _scope(db, task, body)
    if expected_standing is not None and (scope["policy_hash"], scope["draft_hash"]) != expected_standing:
        raise buffer._error("ISSUE_CHANGED", "The approved producer policy or draft changed before indexing")
    digest = scope["topic_sha256"]
    decision, plan = history.index_plan(topic)
    if body.op == "preview":
        return _response(decision, digest)
    run_id = operation_id(tenant, task_id, body.scheduled_for)
    step = broker._step(db, tenant, run_id)
    if step is not None:
        saved = json.loads(step.input_json)
        if saved.get("slot") != scope:
            raise buffer._error("ISSUE_CHANGED", "This occurrence already has an index for another draft")
        if step.status != "pending":
            return _response(decision, digest, run_id=run_id, code=json.loads(step.output_json).get("code"))
        batch, op = saved["batch"], "read"
        if batch["deadline_at_ms"] <= broker.now_ms():
            code = json.loads(step.output_json).get("code") or "MATERIAL_TOPIC_INDEX_UNAVAILABLE"
            _finish(db, step, run_id, code=code)
            return _response(decision, digest, run_id=run_id, code=code)
    elif plan is None or body.op == "read":
        return _response(decision, digest)
    else:
        if scope.get("policy_metered") is False:
            return _response(decision, digest, code="MATERIAL_TOPIC_INDEX_BUDGET_DENIED")
        model, texts = plan
        digests = _select_managed_digests(texts, model, len(texts))
        if len(digests) != len(texts) or not digests:
            return _response(decision, digest, code="MATERIAL_TOPIC_INDEX_LIMIT")
        batch = {"id": sha256(compact([broker.VERSION, run_id, model, digests]).encode()).hexdigest(),
                 "model": model, "digests": digests,
                 "deadline_at_ms": min(broker.now_ms() + broker.LEASE_MS, scope["slot_at_ms"])}
        try:
            _entries(history, topic, batch)
        except OccurrenceStopped as exc:
            return _response(decision, digest, code=exc.code)
        db.add(AgentRunOrm(id=run_id, tenant_id=tenant, agent_task_id=task_id, channel_id=task.channel_id,
            graph_name=GRAPH, trigger_type="api", status="running", model=model, started_at=datetime.now(UTC)))
        db.flush()
        append_run_step(db, tenant_id=tenant, agent_run_id=run_id, step_name=broker.STEP,
                        status="pending", input_payload={"slot": scope, "batch": batch})
        op = "ensure"
    db.commit()

    try:
        context_entries(db, run_id, scope, batch)
        db.rollback()
        receipt = broker._request(scope, run_id, batch, op)
        if receipt is None and op == "ensure":
            receipt = broker._request(scope, run_id, batch, "read")
        vectors, code = _vectors(batch, receipt, version=broker.VERSION)
        if vectors is not None and len(batch["digests"]) > MAX_ENTRIES and any(
                len(vector) != EXTENDED_DIMENSIONS for vector in vectors.values()):
            vectors, code = None, "MATERIAL_TOPIC_INDEX_RESULT_INVALID"
        broker._check_actor(scope)
        task, _, _ = _current(db, run_id, scope, batch, lock=True)
        lock_channel(db, tenant, task.channel_id)
        scope_now, history, topic = _scope(db, task, body)
        if scope_now != scope:
            raise OccurrenceStopped()
        step = broker._step(db, tenant, run_id)
        if step is not None and step.status == "pending" and vectors is not None:
            _entries(history, topic, batch)
            store_vectors(db, tenant, task.channel_id, batch["model"], vectors)
            _finish(db, step, run_id, count=len(vectors))
        elif step is not None and step.status == "pending":
            if code in TERMINAL_CODES:
                _finish(db, step, run_id, code=code)
            else:
                step.output_json = json.dumps({"code": code})
        return _response(history.compare(topic), digest, run_id=run_id, code=code)
    except OccurrenceStopped as exc:
        db.rollback()
        return _response(decision, digest, run_id=run_id, code=exc.code)
