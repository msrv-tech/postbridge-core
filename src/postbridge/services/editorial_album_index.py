"""One bounded Hosted embedding batch for a scheduled editorial album."""

from datetime import UTC, datetime
from hashlib import sha256
import json
from time import time
from types import SimpleNamespace

import httpx
from sqlalchemy import select

from postbridge.agent.storage import append_run_step
from postbridge.config import get_settings
from postbridge.domain.errors import ValidationError
from postbridge.integrations.material_mcp import OCCURRENCE_ERRORS, OccurrenceStopped, _invalid_constant, _max_read, compact
from postbridge.models.domain import AgentRunOrm, AgentRunStepOrm, AgentTaskOrm
from postbridge.services.material_mcp_context import now_ms
from postbridge.services.material_selections import _assert_actor
from postbridge.services.material_topic_index import (
    MAX_ENTRIES, MAX_NETWORK_SECONDS, MAX_RESPONSE_BYTES, _model, _select_digests, _vectors, store_vectors,
)
from postbridge.services.topic_novelty import Topic, TopicHistory, exact_text_digest, lock_channel


VERSION = "editorial_album_topic_index.v1"
STEP = "editorial_album_topic_index"
LEASE_MS = 40_000


class AlbumScopeError(ValidationError):
    """The scheduled album cannot reuse this scope or its index result."""


def _stamp(value):
    return int((value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp() * 1000) if value else None


def _policy(task):
    return sha256(compact([task.tenant_id, task.id, task.channel_id, task.created_by, task.mode, task.goal_text,
                           task.editorial_instructions, task.task_config_json, task.schedule_cron, task.timezone,
                           task.model_name, task.provider_config_id, task.autonomy_mode, task.content_item_id]).encode()).hexdigest()


def claimed_slot(task, due):
    """Call under the original scheduler claim, after advancing next_run_at."""
    return {"tenant_id": task.tenant_id, "task_id": task.id, "channel_id": task.channel_id,
            "actor_id": task.created_by, "slot_at_ms": _stamp(due), "next_slot_at_ms": _stamp(task.next_run_at),
            "policy_hash": _policy(task)}


def _current(db, run_id, slot, *, lock):
    task_stmt = select(AgentTaskOrm).where(AgentTaskOrm.tenant_id == slot["tenant_id"], AgentTaskOrm.id == slot["task_id"])
    run_stmt = select(AgentRunOrm).where(AgentRunOrm.tenant_id == slot["tenant_id"], AgentRunOrm.id == run_id)
    if lock:
        task_stmt, run_stmt = task_stmt.with_for_update(), run_stmt.with_for_update()
    task = db.scalar(task_stmt.execution_options(populate_existing=True))
    run = db.scalar(run_stmt.execution_options(populate_existing=True))
    if "fiction_release_id" in slot:
        from postbridge.services.editorial_fiction import verify_index_scope

        verify_index_scope(db, task, run, slot)
        return task
    if (task is None or run is None or run.status != "running" or run.trigger_type != "scheduled"
            or run.agent_task_id != task.id or run.channel_id != slot["channel_id"] or task.status != "active"
            or not slot["actor_id"] or _policy(task) != slot["policy_hash"]
            or _stamp(task.next_run_at) != slot["next_slot_at_ms"]
            or slot["next_slot_at_ms"] is None or not slot["slot_at_ms"] < slot["next_slot_at_ms"]):
        raise OccurrenceStopped()
    return task


def _step(db, tenant, run_id):
    return db.scalar(select(AgentRunStepOrm).where(
        AgentRunStepOrm.tenant_id == tenant, AgentRunStepOrm.agent_run_id == run_id,
        AgentRunStepOrm.step_name == STEP).execution_options(populate_existing=True))


def _entries(db, channel_id, tenant, batch):
    if batch["deadline_at_ms"] <= now_ms():
        raise OccurrenceStopped("MATERIAL_PROBE_EXPIRED")
    if _model(db, tenant) != batch["model"]:
        raise OccurrenceStopped()
    available = TopicHistory(db, tenant, channel_id).eligible_index_texts(Topic(""))
    available.update({exact_text_digest(text): text for text in batch["candidate_texts"]})
    if any(digest not in available for digest in batch["digests"]):
        raise OccurrenceStopped()
    return [{"digest": digest, "text": available[digest]} for digest in batch["digests"]]


def context(db, tenant, task_id, run_id, body):
    if not isinstance(body, dict) or set(body) != {"batch_id"} or not isinstance(body["batch_id"], str):
        raise OccurrenceStopped("MATERIAL_PROBE_INVALID_CONTEXT")
    step = _step(db, tenant, run_id)
    if step is None or step.status != "pending":
        raise OccurrenceStopped("MATERIAL_PROBE_INVALID_CONTEXT")
    saved = json.loads(step.input_json)
    slot, batch = saved["slot"], saved["batch"]
    if slot["tenant_id"] != tenant or slot["task_id"] != task_id or batch["id"] != body["batch_id"]:
        raise OccurrenceStopped("MATERIAL_PROBE_INVALID_CONTEXT")
    if slot.get("managed_topic_index") is True:
        from postbridge.services.managed_output_topic_index import context_entries

        entries = context_entries(db, run_id, slot, batch)
    else:
        _current(db, run_id, slot, lock=False)
        entries = _entries(db, slot["channel_id"], tenant, batch)
    return {**{key: slot[key] for key in ("tenant_id", "task_id", "channel_id", "actor_id", "slot_at_ms", "policy_hash")},
            **({"managed_topic_index": True} if slot.get("managed_topic_index") is True
                and len(batch["digests"]) > MAX_ENTRIES else {}),
            "run_id": run_id, "batch": {**{key: batch[key] for key in ("id", "model", "deadline_at_ms")},
                                       "entries": entries}}


def _request(slot, run_id, batch, op):
    settings = get_settings()
    remaining = min(batch["deadline_at_ms"] / 1000 - time(), MAX_NETWORK_SECONDS)
    if remaining <= 0 or not settings.saas_base_url or not settings.status_event_webhook_token:
        return None
    endpoint = f"{settings.saas_base_url.rstrip('/')}/internal/agent/editorial-album-topic-index/{run_id}"
    body = {"version": VERSION, "tenant_id": slot["tenant_id"], "task_id": slot["task_id"],
            "batch_id": batch["id"], "op": op}
    try:
        with httpx.Client(timeout=remaining, trust_env=False, follow_redirects=False) as client:
            with client.stream("POST", endpoint, json=body,
                    headers={"X-Core-Event-Token": settings.status_event_webhook_token}) as response:
                result = json.loads(_max_read(response, MAX_RESPONSE_BYTES, time() + remaining), parse_constant=_invalid_constant)
                if response.status_code == 200:
                    return result
                if isinstance(result, dict) and (result.get("version"), result.get("run_id"), result.get("status")) == (
                        VERSION, run_id, "error"):
                    code = result.get("code")
                    if isinstance(code, str) and OCCURRENCE_ERRORS.get(code) == response.status_code:
                        raise OccurrenceStopped(code)
    except (httpx.HTTPError, ValueError, RecursionError):
        return None
    return None


def _proposed_batch(db, slot, run_id, proposals, history):
    candidate_texts, history_texts = [], []
    model = _model(db, slot["tenant_id"])
    if model is None:
        return None
    for candidate, topic in proposals:
        if "possible_duplicate" in (candidate.get("risk_flags") or []):
            continue
        decision, plan = history.index_plan(topic)
        if decision["decision"] == "fresh":
            break
        if plan is not None and plan[0] == model:
            for text in plan[1]:
                (candidate_texts if text == topic.embedding_text else history_texts).append(text)
    digests = _select_digests(dict.fromkeys([*candidate_texts, *history_texts]))
    if not digests:
        return None
    batch_id = sha256(compact([VERSION, run_id, model, digests]).encode()).hexdigest()
    return {"id": batch_id, "model": model, "deadline_at_ms": now_ms() + LEASE_MS, "digests": digests,
            "candidate_texts": [text for text in dict.fromkeys(candidate_texts) if exact_text_digest(text) in digests]}


def _check_actor(slot):
    settings = get_settings()
    if not settings.saas_base_url or not settings.status_event_webhook_token:
        raise OccurrenceStopped("MATERIAL_AUTH_SERVICE_UNAVAILABLE")
    try:
        _assert_actor(SimpleNamespace(tenant_id=slot["tenant_id"], created_by=slot["actor_id"]))
    except httpx.HTTPError:
        raise OccurrenceStopped("MATERIAL_AUTH_SERVICE_UNAVAILABLE") from None


def measure(db, run_id, slot, proposals, history):
    try:
        return _measure(db, run_id, slot, proposals, history)
    except (OccurrenceStopped, ValidationError) as exc:
        # Failure closes readback and drops any transient candidate text before the run commits.
        step = _step(db, slot["tenant_id"], run_id)
        if step is not None and step.status == "pending":
            saved = json.loads(step.input_json)
            if saved["slot"] == slot:
                batch = saved["batch"]
                step.status = "error"
                step.input_json = json.dumps({"slot": slot, "batch_id": batch["id"], "digests": batch["digests"]})
                step.output_json = json.dumps({"code": exc.code})
                step.completed_at = datetime.now(UTC)
        raise AlbumScopeError(code=exc.code, message="The scheduled album no longer has current authorization") from None


def _measure(db, run_id, slot, proposals, history):
    tenant, channel = slot["tenant_id"], slot["channel_id"]
    batch = _proposed_batch(db, slot, run_id, proposals, history)
    db.commit()  # No materialization savepoint or row locks span Hosted access.
    _check_actor(slot)
    _current(db, run_id, slot, lock=True)
    if batch is None:
        lock_channel(db, tenant, channel)
        return {}, None
    step = _step(db, tenant, run_id)
    op = "ensure"
    if step:
        saved = json.loads(step.input_json)
        if step.status != "pending" or saved["slot"] != slot or saved["batch"]["digests"] != batch["digests"]:
            raise OccurrenceStopped()
        batch, op = saved["batch"], "read"
    else:
        _entries(db, channel, tenant, batch)
        step = append_run_step(db, tenant_id=tenant, agent_run_id=run_id, step_name=STEP,
                               status="pending", input_payload={"slot": slot, "batch": batch})
    db.commit()

    response = _request(slot, run_id, batch, op)
    if response is None and op == "ensure":
        response = _request(slot, run_id, batch, "read")
    vectors, code = _vectors(batch, response, version=VERSION)
    _check_actor(slot)
    _current(db, run_id, slot, lock=True)
    lock_channel(db, tenant, channel)
    if batch["deadline_at_ms"] <= now_ms():
        vectors, code = None, "MATERIAL_TOPIC_INDEX_UNAVAILABLE"
    if vectors is not None:
        _entries(db, channel, tenant, batch)
        store_vectors(db, tenant, channel, batch["model"], vectors)
    step.status = "ok" if vectors is not None else "warning"
    step.input_json = json.dumps({"slot": slot, "batch_id": batch["id"], "digests": batch["digests"]})
    step.output_json = json.dumps({"code": code, "result_count": len(vectors or {})})
    step.completed_at = datetime.now(UTC)
    db.flush()
    model = batch["model"]
    return {i: (model, vector) for i, (_, topic) in enumerate(proposals)
            if (vector := (vectors or {}).get(exact_text_digest(topic.embedding_text)))}, code
