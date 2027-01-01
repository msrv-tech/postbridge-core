"""Hosted broker for a bounded managed editorial embedding batch."""

from datetime import UTC, datetime
import json
from time import time
from types import SimpleNamespace

import httpx
from sqlalchemy import select

from postbridge.config import get_settings
from postbridge.integrations.material_mcp import OCCURRENCE_ERRORS, OccurrenceStopped, _invalid_constant, _max_read
from postbridge.models.domain import AgentRunStepOrm
from postbridge.services.material_mcp_context import now_ms
from postbridge.services.material_selections import _assert_actor
from postbridge.services.material_topic_index import MAX_ENTRIES, MAX_NETWORK_SECONDS, MAX_RESPONSE_BYTES


VERSION = "editorial_album_topic_index.v1"
STEP = "editorial_album_topic_index"
LEASE_MS = 40_000


def _stamp(value):
    return int((value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp() * 1000) if value else None


def _step(db, tenant, run_id):
    return db.scalar(select(AgentRunStepOrm).where(
        AgentRunStepOrm.tenant_id == tenant, AgentRunStepOrm.agent_run_id == run_id,
        AgentRunStepOrm.step_name == STEP).execution_options(populate_existing=True))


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
    if slot.get("managed_topic_index") is not True:
        raise OccurrenceStopped()
    from postbridge.services.managed_output_topic_index import context_entries

    entries = context_entries(db, run_id, slot, batch)
    return {**{key: slot[key] for key in ("tenant_id", "task_id", "channel_id", "actor_id", "slot_at_ms", "policy_hash")},
            **({"managed_topic_index": True} if len(batch["digests"]) > MAX_ENTRIES else {}),
            **({"producer_policy": slot["producer_policy"]} if slot.get("producer_policy") else {}),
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


def _check_actor(slot):
    settings = get_settings()
    if not settings.saas_base_url or not settings.status_event_webhook_token:
        raise OccurrenceStopped("MATERIAL_AUTH_SERVICE_UNAVAILABLE")
    try:
        _assert_actor(SimpleNamespace(tenant_id=slot["tenant_id"], created_by=slot["actor_id"]))
    except httpx.HTTPError:
        raise OccurrenceStopped("MATERIAL_AUTH_SERVICE_UNAVAILABLE") from None
