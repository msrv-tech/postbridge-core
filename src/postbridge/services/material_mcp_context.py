"""Durable authority for one hosted material run or ready refill."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import time
from types import SimpleNamespace
from uuid import uuid4
import json

from sqlalchemy import select

from postbridge.domain.errors import PostbridgeError
from postbridge.integrations.material_mcp import SOURCE_OVERLOADED, VERSION, OccurrenceStopped, is_mcp, probe_id, schema_validator
from postbridge.models.domain import AgentRunOrm, AgentTaskOrm
from postbridge.models.ready_release import ReadyReleaseBufferOrm
from postbridge.services import ready_release_buffer as buffer

OCCURRENCE_MS = 76_000
WORKER_MS = 34_000
TICKET_MS = 240_000
SOURCE_OVERLOAD_PAUSE_MS = 60_000


def now_ms():
    return int(time() * 1000)


def _task(db, tenant, task_id, *, lock):
    stmt = select(AgentTaskOrm).where(AgentTaskOrm.id == task_id, AgentTaskOrm.tenant_id == tenant)
    if lock:
        stmt = stmt.with_for_update()
    return db.scalar(stmt.execution_options(populate_existing=True))


def _ready_row(db, tenant, task_id, *, lock):
    stmt = select(ReadyReleaseBufferOrm).where(
        ReadyReleaseBufferOrm.task_id == task_id, ReadyReleaseBufferOrm.tenant_id == tenant)
    if lock:
        stmt = stmt.with_for_update()
    return db.scalar(stmt.execution_options(populate_existing=True))


def _run(db, tenant, run_id, *, lock):
    stmt = select(AgentRunOrm).where(AgentRunOrm.id == run_id, AgentRunOrm.tenant_id == tenant)
    if lock:
        stmt = stmt.with_for_update()
    return db.scalar(stmt.execution_options(populate_existing=True))


def has_mcp_source(config):
    return any(is_mcp(source) for source in config.get("providers", ()))


def has_mcp_refill(row):
    if not row or row.settings.get("source_mode") == "prepared_video" or not row.settings.get("sources"):
        return False
    pairs = dict.fromkeys((probe["source_id"], probe["query"]) for probe in row.settings.get("sources", ()))
    selected = list(pairs)[:row.settings["max_attempts"]]
    return any(is_mcp(source) for source, _ in selected)


@dataclass(frozen=True)
class Search:
    source: str
    phase: str
    index: int
    queries: tuple[str, ...]

    @property
    def first(self):
        return self.phase == "first"


def planned_searches(policy, *, first_enabled=False, probes=None):
    if probes is not None:
        return [Search(item.source_id, "regular", policy.queries.index(item.query), (item.query,)) for item in probes]
    result = []
    if first_enabled and policy.first_topic:
        first = tuple(dict.fromkeys(policy.first_queries or [policy.first_topic]))
        for source in policy.providers:
            if is_mcp(source):
                result.extend(Search(source, "first", policy.first_queries.index(q), (q,)) for q in first)
            else:
                result.append(Search(source, "first", 0, first))
    for source in policy.providers:
        result.extend(Search(source, "regular", policy.queries.index(q), (q,)) for q in dict.fromkeys(policy.queries))
    return result


def query_values(policy, search):
    from postbridge.services.material_selections import _first_year

    query = {"query": search.queries[0], "limit": 6}
    place = policy.first_place if search.first else None
    if places := ([place] if place else policy.places):
        query["places"] = places
    if place:
        query["first_place"] = place
    if policy.exact_year:
        year = _first_year(policy) if search.first else None
        query.update(year_from=year or policy.year_from, year_to=year or policy.year_to)
        if year:
            query["first_year"] = year
    return query


def _plan_data(searches):
    return [{"source": item.source, "phase": item.phase, "index": item.index, "queries": list(item.queries)}
            for item in searches]


def dispatch_ticket(db, tenant, task_id, now):
    """The dispatcher alone may open a new refill ticket."""
    task = _task(db, tenant, task_id, lock=True)
    row = _ready_row(db, tenant, task_id, lock=True)
    if not task or task.status != "active" or not task.next_run_at or not row or not row.active:
        return None
    stamp = int(now.timestamp() * 1000)
    due = row.next_refill_at
    if due and not due.tzinfo:
        due = due.replace(tzinfo=UTC)
    if not has_mcp_refill(row):
        return (task_id, tenant) if due is None or due <= now else None
    state = row.material_refill or {}
    if state.get("status") in ("pending", "active") and state.get("policy_epoch") == row.policy_epoch:
        expiry = min(state.get("ticket_until_ms", 0),
                     state.get("occurrence_expires_at_ms", state.get("ticket_until_ms", 0)))
        if expiry <= stamp:
            row.material_refill = {**state, "status": "closed", "result": "MATERIAL_PROBE_EXPIRED"}
            row.next_refill_at = now + timedelta(minutes=1)
            return None
        return (task_id, tenant, state["ticket_id"]) if state.get("worker_until_ms", 0) <= stamp else None
    if due is not None and due > now:
        return None
    ticket = str(uuid4())
    row.material_refill = {"status": "pending", "ticket_id": ticket, "policy_epoch": row.policy_epoch,
                           "ticket_until_ms": stamp + TICKET_MS,
                           "due_watermark": row.next_refill_at.isoformat() if row.next_refill_at else None}
    return task_id, tenant, ticket


class ActiveOccurrence:
    def __init__(self, db, tenant, source_id, *, run_id=None, consumer_id=None, ticket_id=None):
        self.db, self.tenant, self.source_id = db, tenant, source_id
        self.run_id, self.consumer_id, self.ticket_id = run_id, consumer_id, ticket_id
        self.fence = str(uuid4())

    def rows(self, *, lock):
        consumer = _task(self.db, self.tenant, self.consumer_id, lock=lock) if self.consumer_id else None
        task = _task(self.db, self.tenant, self.source_id, lock=lock)
        if self.consumer_id:
            owner = _ready_row(self.db, self.tenant, self.consumer_id, lock=lock)
            state = (owner.material_refill or {}) if owner else {}
        else:
            owner = _run(self.db, self.tenant, self.run_id, lock=lock)
            trace = json.loads(owner.trace_json or "{}") if owner else {}
            state = trace.get("material_probe_state") or {}
        return task, consumer, owner, state

    def write(self, owner, state):
        if self.consumer_id:
            owner.material_refill = state
        else:
            trace = json.loads(owner.trace_json or "{}")
            owner.trace_json = json.dumps({**trace, "material_probe_state": state})

    def claim(self, *, timestamp=None):
        from postbridge.services.material_selections import (
            SOURCE_GRAPH, SelectionPolicy, _policy_revision, _ready, retired_object_policy, validate_buffer_probes,
        )
        from postbridge.services.material_stock import active_refill
        from postbridge.services.ready_release_refill import configured_source

        stamp = timestamp if timestamp is not None else now_ms()
        task, consumer, owner, state = self.rows(lock=True)
        if not task or not owner:
            return None
        if self.consumer_id:
            if (not consumer or not owner.active or not has_mcp_refill(owner)
                    or state.get("ticket_id") != self.ticket_id or state.get("policy_epoch") != owner.policy_epoch
                    or state.get("ticket_until_ms", 0) <= stamp or state.get("status") not in ("pending", "active")):
                return None
        elif owner.status != "queued" or owner.graph_name != SOURCE_GRAPH or owner.agent_task_id != task.id:
            return None
        if active_refill(self.db, task, stamp, except_task=self.consumer_id):
            return None
        if state.get("worker_until_ms", 0) > stamp:
            return None
        if state.get("status") == "active":
            try:
                self.validate(task, consumer, owner, state, stamp)
            except OccurrenceStopped as exc:
                self.close(owner, state, exc.code, stamp)
                return False
            self.write(owner, {**state, "fence": self.fence,
                               "worker_until_ms": min(stamp + WORKER_MS, state["occurrence_expires_at_ms"])})
            return True
        if task.status != "active" or not task.created_by:
            self.close(owner, state, "MATERIAL_PROBE_STALE", stamp)
            return None
        config = json.loads(task.task_config_json or "{}").get("materials", {}).get("source")
        if not config or retired_object_policy(config) or task.mode != "topic_scout":
            self.close(owner, state, "MATERIAL_PROBE_STALE", stamp)
            return False
        policy = SelectionPolicy.model_validate(config)
        revision = _policy_revision(config)
        expiry = stamp + OCCURRENCE_MS
        if self.consumer_id:
            settings = buffer.ReadyBufferSettings.model_validate(owner.settings)
            try:
                chosen, _ = configured_source(self.db, consumer, settings)
            except (PostbridgeError, ValueError, OccurrenceStopped):
                self.close(owner, state, "MATERIAL_PROBE_STALE", stamp)
                return None
            due = owner.next_refill_at.isoformat() if owner.next_refill_at else None
            if (consumer.status != "active" or not consumer.created_by or not consumer.next_run_at
                    or chosen.id != task.id or consumer.channel_id != task.channel_id
                    or due != state["due_watermark"]):
                self.close(owner, state, "MATERIAL_PROBE_STALE", stamp)
                return None
            probes = list(dict.fromkeys(settings.sources))[:settings.max_attempts]
            validate_buffer_probes(config, probes)
            searches = planned_searches(policy, probes=probes)
            expiry = min(expiry, state["ticket_until_ms"])
            occurrence = {"kind": "ready_buffer", "consumer_task_id": consumer.id, "refill_ticket_id": self.ticket_id,
                          "lease_until_ms": expiry, "policy_epoch": owner.policy_epoch,
                          "policy_hash": buffer._policy(consumer, owner)}
            consumer_actor = {"consumer_actor_id": consumer.created_by}
        else:
            frozen = json.loads(owner.trace_json)["material_request"]["source"]
            if owner.channel_id != task.channel_id or _policy_revision(frozen) != revision or not policy.mcp_sources:
                self.close(owner, state, "MATERIAL_PROBE_STALE", stamp)
                return None
            ready = self.db.scalar(_ready(self.db, task.tenant_id, task.id).limit(1))
            searches = planned_searches(policy, first_enabled=not ready)
            occurrence = {"kind": "material_run", "run_id": owner.id}
            consumer_actor = {}
            owner.started_at = owner.started_at or datetime.fromtimestamp(stamp / 1000, UTC)
        self.write(owner, {**state, "status": "active", "fence": self.fence,
            "worker_until_ms": min(stamp + WORKER_MS, expiry), "occurrence_expires_at_ms": expiry,
            "occurrence": occurrence, "source_task_id": task.id, "source_actor_id": task.created_by,
            "source_revision": revision, "channel_id": task.channel_id, **consumer_actor,
            "searches": _plan_data(searches), "ordinal": 0, "active_probe": None, "attempts": []})
        return True

    def close(self, owner, state, code, stamp):
        state = {key: value for key, value in state.items() if key != "active_topic_index"}
        if self.consumer_id:
            if owner and (owner.material_refill or {}).get("ticket_id") == self.ticket_id:
                owner.material_refill = {**state, "status": "closed", "result": code}
                owner.next_refill_at = datetime.fromtimestamp(stamp / 1000, UTC) + timedelta(minutes=1)
        elif owner:
            owner.status, owner.error_code, owner.completed_at = "failed", code, datetime.fromtimestamp(stamp / 1000, UTC)
            if state:
                self.write(owner, {**state, "status": "closed", "result": code})

    def validate(self, task, consumer, owner, state, stamp):
        from postbridge.services.material_selections import SOURCE_GRAPH, _policy_revision, retired_object_policy
        from postbridge.services.ready_release_refill import configured_source

        if not owner or state.get("status") != "active":
            raise OccurrenceStopped("MATERIAL_PROBE_INVALID_CONTEXT")
        if state["occurrence_expires_at_ms"] <= stamp:
            raise OccurrenceStopped("MATERIAL_PROBE_EXPIRED")
        if (not task or task.status != "active" or task.mode != "topic_scout" or not task.created_by
                or state["source_task_id"] != task.id or state["channel_id"] != task.channel_id
                or state["source_actor_id"] != task.created_by):
            raise OccurrenceStopped()
        config = json.loads(task.task_config_json).get("materials", {}).get("source")
        if not config or retired_object_policy(config) or state["source_revision"] != _policy_revision(config):
            raise OccurrenceStopped()
        if self.consumer_id:
            occurrence = state["occurrence"]
            if (not consumer or not consumer.next_run_at or not owner.active or consumer.status != "active"
                    or consumer.channel_id != task.channel_id or owner.channel_id != task.channel_id
                    or consumer.created_by != state["consumer_actor_id"] or self.ticket_id != state["ticket_id"]
                    or owner.policy_epoch != occurrence["policy_epoch"]
                    or buffer._policy(consumer, owner) != occurrence["policy_hash"]):
                raise OccurrenceStopped()
            settings = buffer.ReadyBufferSettings.model_validate(owner.settings)
            try:
                selected, _ = configured_source(self.db, consumer, settings)
            except (PostbridgeError, ValueError):
                raise OccurrenceStopped() from None
            if selected.id != task.id:
                raise OccurrenceStopped()
        elif (owner.status != "queued" or owner.agent_task_id != task.id or owner.graph_name != SOURCE_GRAPH
              or owner.channel_id != task.channel_id):
            raise OccurrenceStopped()
        return config

    def current(self, *, lock=True):
        task, consumer, owner, state = self.rows(lock=lock)
        stamp = now_ms()
        if state.get("fence") != self.fence:
            raise OccurrenceStopped()
        if state["occurrence_expires_at_ms"] <= stamp:
            raise OccurrenceStopped("MATERIAL_PROBE_EXPIRED")
        if state["worker_until_ms"] <= stamp:
            raise OccurrenceStopped()
        config = self.validate(task, consumer, owner, state, stamp)
        return task, consumer, owner, state, config

    @staticmethod
    def _active_source_pause(task, state, source, stamp):
        # Even if the timer expires during other work, an overloaded source
        # gets no additional search in this occurrence.
        for attempt in state["attempts"]:
            if attempt["provider"] == source and attempt["status"] == SOURCE_OVERLOADED:
                return {key: attempt[key] for key in ("probe_id", "next_read_at_ms")}
        runtime = task.material_source_backoff or {}
        pause = runtime.get(state["source_revision"], {}).get(source)
        return pause if pause and pause["next_read_at_ms"] > stamp else None

    def begin(self, ordinal):
        task, consumer, owner, state, config = self.current()
        if ordinal != state["ordinal"]:
            raise OccurrenceStopped()
        search = Search(**state["searches"][ordinal])
        if is_mcp(search.source) and (pause := self._active_source_pause(task, state, search.source, now_ms())):
            return None, pause
        identity = {"version": VERSION, "tenant_id": self.tenant, "source_task_id": task.id,
                    "source_revision": state["source_revision"], "occurrence": state["occurrence"],
                    "source_id": search.source, "query_slot": {"phase": search.phase, "index": search.index}}
        if state.get("active_probe"):
            active = state["active_probe"]
            if active["ordinal"] != ordinal or active["probe_id"] != probe_id(identity):
                raise OccurrenceStopped()
        else:
            active = {"probe_id": probe_id(identity), "ordinal": ordinal, "deadline_at_ms": state["occurrence_expires_at_ms"]}
        self.write(owner, {**state, "active_probe": active,
            "worker_until_ms": min(now_ms() + WORKER_MS, state["occurrence_expires_at_ms"])})
        self.db.commit()
        return identity, active["deadline_at_ms"]

    def advance(self, ordinal, attempt):
        task, _, owner, state, _ = self.current()
        if state["ordinal"] != ordinal:
            raise OccurrenceStopped()
        if attempt["status"] == SOURCE_OVERLOADED and not attempt.get("skipped"):
            search = Search(**state["searches"][ordinal])
            probe = state.get("active_probe") or {}
            if not is_mcp(search.source) or attempt["provider"] != search.source or probe.get("ordinal") != ordinal:
                raise OccurrenceStopped("MATERIAL_PROBE_INVALID_CONTEXT")
            stamp = now_ms()
            pause = {"probe_id": probe["probe_id"], "next_read_at_ms": stamp + SOURCE_OVERLOAD_PAUSE_MS}
            runtime = task.material_source_backoff or {}
            active = {}
            for revision, sources in runtime.items():
                current = {source: saved for source, saved in sources.items() if saved["next_read_at_ms"] > stamp}
                if current:
                    active[revision] = current
            active.setdefault(state["source_revision"], {})[search.source] = pause
            task.material_source_backoff = active
            attempt = {**attempt, **pause}
        state.pop("active_topic_index", None)
        self.write(owner, {**state, "ordinal": ordinal + 1, "active_probe": None,
                           "attempts": [*state["attempts"], attempt]})
        self.db.commit()

    def actors(self, state):
        for actor in dict.fromkeys(filter(None, (state["source_actor_id"], state.get("consumer_actor_id")))):
            yield SimpleNamespace(tenant_id=self.tenant, created_by=actor)


def probe_context(db, tenant, source_id, received_id, identity):
    from postbridge.services.material_selections import SelectionPolicy

    if (not schema_validator("ProbeContextRequest").is_valid(identity) or identity["tenant_id"] != tenant
            or identity["source_task_id"] != source_id or probe_id(identity) != received_id):
        raise OccurrenceStopped("MATERIAL_PROBE_INVALID_CONTEXT")
    occurrence = identity["occurrence"]
    kwargs = ({"run_id": occurrence["run_id"]} if occurrence["kind"] == "material_run" else
              {"consumer_id": occurrence["consumer_task_id"], "ticket_id": occurrence["refill_ticket_id"]})
    work = ActiveOccurrence(db, tenant, source_id, **kwargs)
    task, consumer, owner, state = work.rows(lock=False)
    stamp = now_ms()
    if not state or state.get("occurrence") != occurrence:
        raise OccurrenceStopped("MATERIAL_PROBE_INVALID_CONTEXT")
    config = work.validate(task, consumer, owner, state, stamp)
    active = state.get("active_probe")
    if (not active or active["probe_id"] != received_id or active["ordinal"] != state["ordinal"]
            or state["source_revision"] != identity["source_revision"]
            or state["worker_until_ms"] <= stamp or active["deadline_at_ms"] <= stamp):
        raise OccurrenceStopped()
    search = Search(**state["searches"][active["ordinal"]])
    if (search.source != identity["source_id"] or search.phase != identity["query_slot"]["phase"]
            or search.index != identity["query_slot"]["index"] or not is_mcp(search.source)):
        raise OccurrenceStopped("MATERIAL_PROBE_INVALID_CONTEXT")
    return {"tenant_id": tenant, "source_task_id": source_id, "source_actor_id": task.created_by,
            **({"consumer_actor_id": consumer.created_by} if consumer else {}),
            "current_source_revision": state["source_revision"], "channel_id": task.channel_id,
            "source_descriptor": config["mcp_sources"][search.source],
            "approved_query_values": query_values(SelectionPolicy.model_validate(config), search),
            "occurrence": occurrence, "occurrence_expires_at_ms": state["occurrence_expires_at_ms"],
            "active_probe": active}
