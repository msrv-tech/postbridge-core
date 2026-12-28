"""One governed topic-index batch for a committed hosted material occurrence."""

from hashlib import sha256
import json
from time import monotonic, time
from uuid import NAMESPACE_URL, uuid5

import httpx

from postbridge.agent.embeddings import _resolve_embedding_provider
from postbridge.agent.tools import upsert_content_embedding
from postbridge.config import get_settings
from postbridge.domain.errors import ConfigurationError
from postbridge.integrations.material_mcp import (
    OCCURRENCE_ERRORS, OccurrenceStopped, _invalid_constant, _max_read, compact, probe_id, schema_validator,
)
from postbridge.services.material_mcp_context import ActiveOccurrence, now_ms, probe_context
from postbridge.services.topic_novelty import (
    TOPIC_INDEX_KIND, Topic, TopicHistory, _usable_vector, exact_text_digest, lock_channel,
)


VERSION = "material_topic_index.v1"
MAX_ENTRIES = 9
MAX_ENTRY_CHARS = 2048
MAX_TEXT_BYTES = 12_000
MAX_RESPONSE_BYTES = 1_000_000
MAX_VECTOR_DIMENSIONS = 4096
MAX_NETWORK_SECONDS = 12
PENDING_CODES = {
    "MATERIAL_TOPIC_INDEX_UNAVAILABLE", "MATERIAL_TOPIC_INDEX_BUDGET_DENIED",
    "MATERIAL_TOPIC_INDEX_IN_PROGRESS", "MATERIAL_TOPIC_INDEX_OUTCOME_UNKNOWN",
    "MATERIAL_TOPIC_INDEX_LIMIT", "MATERIAL_TOPIC_INDEX_RESULT_INVALID", "MATERIAL_TOPIC_INDEX_UNCLAIMED",
}


def _batch_id(probe, model, digests):
    return sha256(compact([VERSION, probe, model, digests]).encode()).hexdigest()


def _model(db, tenant):
    try:
        _, model = _resolve_embedding_provider(db, tenant_id=tenant)
    except ConfigurationError:
        return None
    return model if isinstance(model, str) and 1 <= len(model) <= 128 else None


def _select_digests(texts, *, max_entries=MAX_ENTRIES, max_text_bytes=MAX_TEXT_BYTES):
    digests, total = [], 0
    for text in texts:
        size = len(text.encode("utf-8"))
        if not 1 <= len(text) <= MAX_ENTRY_CHARS or total + size > max_text_bytes:
            continue
        digests.append(exact_text_digest(text))
        total += size
        if len(digests) == max_entries:
            break
    return digests


def _validated_entries(db, tenant, channel, batch):
    if _model(db, tenant) != batch["model"] or batch["deadline_at_ms"] <= now_ms():
        raise OccurrenceStopped()
    topic = Topic(**batch["topic"])
    texts = TopicHistory(db, tenant, channel).eligible_index_texts(topic)
    texts[exact_text_digest(topic.embedding_text)] = topic.embedding_text
    if any(digest not in texts for digest in batch["digests"]):
        raise OccurrenceStopped()
    entries = [{"digest": digest, "text": texts[digest]} for digest in batch["digests"]]
    if _select_digests([entry["text"] for entry in entries]) != batch["digests"]:
        raise OccurrenceStopped()
    return entries


def context(db, tenant, task_id, received_id, body):
    if (not isinstance(body, dict) or set(body) != {"identity", "batch_id"}
            or not isinstance(body["batch_id"], str) or len(body["batch_id"]) != 64):
        raise OccurrenceStopped("MATERIAL_PROBE_INVALID_CONTEXT")
    identity = body["identity"]
    base = probe_context(db, tenant, task_id, received_id, identity)
    occurrence = identity["occurrence"]
    kwargs = ({"run_id": occurrence["run_id"]} if occurrence["kind"] == "material_run" else
              {"consumer_id": occurrence["consumer_task_id"], "ticket_id": occurrence["refill_ticket_id"]})
    work = ActiveOccurrence(db, tenant, task_id, **kwargs)
    task, consumer, owner, state = work.rows(lock=False)
    work.validate(task, consumer, owner, state, now_ms())
    batch = state.get("active_topic_index")
    if (not batch or batch["id"] != body["batch_id"] or batch["probe_id"] != received_id
            or received_id != (state.get("active_probe") or {}).get("probe_id")
            or batch["deadline_at_ms"] > state["worker_until_ms"]):
        raise OccurrenceStopped()
    entries = _validated_entries(db, tenant, task.channel_id, batch)
    return {"probe_context": base,
            "batch": {**{key: batch[key] for key in ("id", "model", "deadline_at_ms")}, "entries": entries}}


def _request(identity, batch, op, deadline):
    settings = get_settings()
    remaining = min(deadline - monotonic(), batch["deadline_at_ms"] / 1000 - time(), MAX_NETWORK_SECONDS)
    if remaining <= 0:
        return None
    endpoint = f"{settings.saas_base_url.rstrip('/')}/internal/agent/material-topic-index/{batch['probe_id']}"
    payload = {"version": VERSION, "identity": identity, "batch_id": batch["id"], "op": op}
    try:
        with httpx.Client(timeout=remaining, follow_redirects=False) as client:
            with client.stream("POST", endpoint, json=payload,
                    headers={"X-Core-Event-Token": settings.status_event_webhook_token}) as response:
                result = json.loads(_max_read(response, MAX_RESPONSE_BYTES, time() + remaining),
                                    parse_constant=_invalid_constant)
                if response.status_code == 200:
                    return result
                if (schema_validator("ProbeError").is_valid(result) and result["probe_id"] == batch["probe_id"]
                        and result["scope"] == "occurrence"
                        and OCCURRENCE_ERRORS.get(result["code"]) == response.status_code):
                    raise OccurrenceStopped(result["code"])
    except (httpx.HTTPError, ValueError, RecursionError):
        return None
    return None


def _vectors(batch, response, *, version=VERSION):
    if (not isinstance(response, dict) or response.get("version") != version
            or response.get("batch_id") != batch["id"]):
        return None, "MATERIAL_TOPIC_INDEX_UNAVAILABLE"
    if response.get("status") == "pending" and set(response) == {"version", "batch_id", "status", "code"}:
        code = response["code"]
        return None, code if isinstance(code, str) and code in PENDING_CODES else "MATERIAL_TOPIC_INDEX_RESULT_INVALID"
    result = response.get("vectors")
    if (set(response) != {"version", "batch_id", "status", "model", "vectors"}
            or response["status"] != "ready" or response["model"] != batch["model"]
            or not isinstance(result, list) or len(result) != len(batch["digests"])):
        return None, "MATERIAL_TOPIC_INDEX_RESULT_INVALID"
    vectors = {}
    for expected, item in zip(batch["digests"], result, strict=True):
        if (not isinstance(item, dict) or set(item) != {"digest", "vector"} or item["digest"] != expected
                or not isinstance(item["vector"], list) or len(item["vector"]) > MAX_VECTOR_DIMENSIONS
                or not (vector := _usable_vector(item["vector"]))):
            return None, "MATERIAL_TOPIC_INDEX_RESULT_INVALID"
        vectors[expected] = vector
    if len({len(vector) for vector in vectors.values()}) != 1:
        return None, "MATERIAL_TOPIC_INDEX_RESULT_INVALID"
    return vectors, None


def ensure(work, identity, topic, plan, local_deadline, authorize):
    """Claim once before egress, then recheck authority and persist exact scoped vectors."""
    db = work.db
    model, texts = plan
    digests = _select_digests(texts)
    if not digests or monotonic() >= local_deadline:
        return "MATERIAL_TOPIC_INDEX_LIMIT"
    task, consumer, owner, state, _ = work.current()
    probe = probe_id(identity)
    active = state.get("active_probe") or {}
    if probe != active.get("probe_id"):
        raise OccurrenceStopped()
    batch = state.get("active_topic_index")
    candidate = {"headline": topic.headline, "place": topic.place, "year": topic.year}
    if state.get("topic_index_used"):
        if (not batch or batch["probe_id"] != probe or batch["topic"] != candidate or batch["model"] != model
                or batch["deadline_at_ms"] <= now_ms()):
            db.commit()
            return "MATERIAL_TOPIC_INDEX_LIMIT"
        op = "read"
    else:
        bound = min(active["deadline_at_ms"], state["worker_until_ms"],
                    now_ms() + int((local_deadline - monotonic()) * 1000))
        batch = {"id": _batch_id(probe, model, digests), "probe_id": probe, "model": model,
                 "deadline_at_ms": bound, "digests": digests, "topic": candidate}
        _validated_entries(db, work.tenant, task.channel_id, batch)
        work.write(owner, {**state, "topic_index_used": True, "active_topic_index": batch})
        op = "ensure"
    actors = tuple(work.actors(state))
    db.commit()

    response = _request(identity, batch, op, local_deadline)
    if response is None and op == "ensure":
        response = _request(identity, batch, "read", local_deadline)
    vectors, code = _vectors(batch, response)
    if vectors is None:
        return code

    authorize(*actors)
    task, _, _, state, _ = work.current()
    if state.get("active_topic_index") != batch:
        raise OccurrenceStopped()
    lock_channel(db, work.tenant, task.channel_id)
    _validated_entries(db, work.tenant, task.channel_id, batch)
    store_vectors(db, work.tenant, task.channel_id, model, vectors)
    if batch["deadline_at_ms"] <= now_ms():
        raise OccurrenceStopped("MATERIAL_PROBE_EXPIRED")
    db.commit()
    return None


def store_vectors(db, tenant, channel, model, vectors):
    for digest, vector in vectors.items():
        key = str(uuid5(NAMESPACE_URL, compact([VERSION, tenant, channel, model, digest])))
        upsert_content_embedding(db, tenant_id=tenant, channel_id=channel, entity_type=TOPIC_INDEX_KIND,
                                 entity_id=key, model_name=model, vector=vector, text_hash=digest)
