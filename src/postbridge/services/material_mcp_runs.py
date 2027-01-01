"""Run hosted material probes through the ordinary picker and guarded buffer bind."""

from datetime import UTC, datetime
import json
from time import monotonic
from types import SimpleNamespace

import httpx

from postbridge.config import get_settings
from postbridge.domain.errors import PostbridgeError
from postbridge.integrations.material_catalog import CatalogError, CatalogueScope
from postbridge.integrations.material_mcp import McpCatalogue, OccurrenceStopped, SOURCE_ERRORS, SOURCE_OVERLOADED, is_mcp, probe_id
from postbridge.integrations.open_material_http import CATALOGUE_BACKOFF
from postbridge.services import material_selections as materials
from postbridge.services import material_stock, material_topic_index, verified_materials
from postbridge.services.material_history import FILE_REPEAT, MaterialHistory
from postbridge.services import ready_release_buffer as buffer
from postbridge.services import ready_release_refill as refill
from postbridge.services.material_mcp_context import ActiveOccurrence, Search, now_ms
from postbridge.services.ready_release_checks import assert_production_route, shortage_stage
from postbridge.services.topic_novelty import INDEX_PENDING, Topic, TopicHistory, lock_channel, selection_topic


def _authorize(task, consumer=None):
    settings = get_settings()
    if (settings.postbridge_app_mode != "saas" or not settings.saas_base_url
            or not settings.status_event_webhook_token or not settings.core_service_token):
        raise OccurrenceStopped("MATERIAL_PROBE_UNAUTHORIZED")
    try:
        for actor in (task, consumer) if consumer else (task,):
            materials._assert_actor(actor)
    except PostbridgeError as exc:
        raise OccurrenceStopped(exc.code) from None
    except httpx.HTTPError:
        raise OccurrenceStopped("MATERIAL_AUTH_SERVICE_UNAVAILABLE") from None


def _ready_probe(search):
    return buffer.SourceProbe(source_id=search.source, query=search.queries[0])


def _buffer_bind(db, consumer, snapshot, probe, now):
    selection = buffer.VerifiedMaterials(
        asset_ids=[frame["asset_id"] for frame in snapshot["frames"]],
        evidence_id=snapshot["version"], fingerprint=snapshot["edition_key"])
    release_ids = buffer.refill(db, consumer.tenant_id, consumer.id,
                                lambda current: [selection] if current == probe else [], now=now)
    return bool(release_ids)


def _prepared_stock(work):
    db = work.db
    task, consumer, row, state, config = work.current()
    _authorize(task, consumer)
    assert_production_route(db, consumer)
    settings = buffer.ReadyBufferSettings.model_validate(row.settings)
    items = buffer._eligible(db, row, buffer._policy(consumer, row))
    now = datetime.now(UTC)
    can_replenish = refill._observe(db, consumer, row, items, now=now)
    if can_replenish:
        refill._start_one(db, consumer, row, settings, items)
    if not can_replenish or sum(item.status != "invalidated" for item in items) >= settings.horizon:
        work.current()
        work.close(row, state, "stock_checked", now_ms())
        return True

    probes = [_ready_probe(Search(**planned)) for planned in state["searches"]]
    try:
        with db.begin_nested():
            reserved = material_stock.reserve_existing(db, task, row, probes,
                revision=state["source_revision"], image_only=consumer.mode != "video_autopilot")
            if not reserved:
                raise material_stock.StockMiss
            probe, snapshot = reserved
            work.current()
            _authorize(task, consumer)
            if not _buffer_bind(db, consumer, snapshot, probe, now):
                raise material_stock.StockMiss
            work.close(row, state, "ready", now_ms())
            return True
    except material_stock.StockMiss:
        pass
    if material_stock.source_pending(db, task, now):
        buffer.record_shortage(db, work.tenant, consumer.id, material_stock.SOURCE_PENDING, stage="materials", now=now)
        work.close(row, state, material_stock.SOURCE_PENDING, now_ms())
        return True
    return False


def _topic(headline, records, *, with_urls):
    record = records[0]
    year = verified_materials.evidence_facts(record).get("date.year") if (
        record.verified_evidence and "object_type" in record.verified_evidence) else record.year
    return Topic(headline, place=record.place or "", year=year,
                 urls=tuple(item.record_url for item in records) if with_urls else ())


def _pick(work, policy, identity, deadline_ms, search, history, image_only, local_deadline):
    first_year = materials._first_year(policy) if search.first else None
    places = [policy.first_place] if search.first and policy.first_place else policy.places
    scope = CatalogueScope(tuple(places), first_year or policy.year_from, first_year or policy.year_to,
                           policy.catalogue_type)
    policy_values = {"first_queries" if search.first else "queries": list(search.queries),
                     "max_frames": 1 if image_only else policy.max_frames}
    if is_mcp(search.source) and search.first:
        policy_values["places"] = places
    narrowed = policy.model_copy(update=policy_values)
    comparison = TopicHistory(work.db, work.tenant, history.channel_id)
    file_history = MaterialHistory.for_channel(work.db, work.tenant, history.channel_id, work.source_id)
    rejected, novelty = {}, []
    index_checked = False
    attempt = {"provider": search.source, "query": search.queries[0], "first_topic": search.first}

    def reject(code):
        rejected[code] = rejected.get(code, 0) + 1

    def check_topic(headline, records, *, match_sources=False):
        nonlocal comparison, index_checked
        # A duplicate that every valid subset would include can be rejected before I/O.
        all_required = is_mcp(search.source) and (len(records) == narrowed.min_frames
                                                 or len({record.record_url for record in records}) == 1)
        topic = _topic(headline, records, with_urls=bool(match_sources or all_required))
        if is_mcp(search.source) and not match_sources and not index_checked:
            decision, plan = comparison.index_plan(topic)
            if plan is not None:
                index_checked = True
                code = material_topic_index.ensure(work, identity, topic, plan, local_deadline, _authorize)
                if code:
                    attempt["topic_index_code"] = code
                else:
                    comparison = TopicHistory(work.db, work.tenant, history.channel_id)
                    decision = comparison.compare(topic)
        else:
            decision = comparison.compare(topic)
        if decision["decision"] == "repeat" or decision["decision"] == "pending" and not match_sources:
            novelty.append(decision)
        return decision["decision"] == "fresh"

    def choose(catalogue):
        return materials._choose(catalogue, narrowed, history.rows, provider=search.source, material_history=file_history,
                                 first=search.first, deadline=local_deadline, check_topic=check_topic, rejected=rejected)

    result = None
    bindings = None
    try:
        if is_mcp(search.source):
            catalogue = McpCatalogue(identity, deadline_ms, scope, reject)
            result = choose(catalogue)
            if result and policy.verified_rules and not work.consumer_id:
                bindings = {record.reference: {"probe_id": catalogue.id, "deadline_at_ms": deadline_ms,
                            "asset_ref": catalogue.records[record.reference][1]["asset_ref"]}
                            for record, _, _, _ in result[2]}
        else:
            with materials.open_catalogue(search.source, scope, local_deadline) as catalogue:
                result = choose(catalogue)
        attempt["status"] = "ready" if result else "insufficient"
    except CatalogError as exc:
        attempt.update(status=exc.code, **exc.backoff_evidence())
    if rejected:
        attempt["rejections"] = rejected
    if not result and novelty and attempt["status"] == "insufficient":
        decision = next((item for item in novelty if item["decision"] == "pending"), novelty[0])
        _record_novelty(attempt, decision)
    if not result and attempt["status"] == "insufficient" and "MATERIAL_TOPIC_REPEAT" in rejected:
        attempt["status"] = "topic_repeat"
    if not result and attempt["status"] == "insufficient" and FILE_REPEAT in rejected:
        attempt["status"] = FILE_REPEAT
    return result, attempt, bindings


def _record_novelty(attempt, decision):
    attempt["status"] = "topic_index_pending" if decision["decision"] == "pending" else "topic_repeat"
    attempt["topic_novelty"] = decision


def _finalize(work, ordinal, identity, deadline_ms, search, result, attempt, bindings):
    db = work.db
    _, _, _, state, _ = work.current(lock=False)
    _authorize(*work.actors(state))
    task, consumer, owner, state, config = work.current()
    active = state["active_probe"] or {}
    if (state["ordinal"] != ordinal or active.get("probe_id") != probe_id(identity)
            or active.get("deadline_at_ms") != deadline_ms or deadline_ms <= now_ms()):
        raise OccurrenceStopped()
    lock_channel(db, work.tenant, task.channel_id)
    edition, headline, photos, queries = result
    decision = TopicHistory(db, work.tenant, task.channel_id).compare(
        _topic(headline, [item[0] for item in photos], with_urls=True))
    existing = list(db.scalars(materials._ready(db, task.tenant_id, task.id)))
    known_editions = {item.edition_key for item in existing}
    file_history = MaterialHistory.for_channel(db, work.tenant, task.channel_id, task.id)
    policy = materials.SelectionPolicy.model_validate(config)
    theme = policy.first_topic if search.first else queries[0]
    if (edition in known_editions or policy.verified_rules and (edition in file_history.editions
            or any(file_history.editions.intersection(verified_materials.legacy_editions(
                record, verified_materials.evidence_facts(record), theme)) for record, _, _, _ in photos))):
        attempt["status"] = "topic_repeat"
        return False
    if decision["decision"] != "fresh":
        _record_novelty(attempt, decision)
        return False
    if file_history.repeats(search.source, photos):
        attempt["status"] = FILE_REPEAT
        return False
    # Actor readback and novelty may take time. Recheck the fence before storage.
    work.current()
    attempts = [*state["attempts"], attempt]
    now = datetime.now(UTC)
    with db.begin_nested():
        run = materials._record_buffer_search(db, task, consumer.id, attempts) if consumer else owner
        snapshot = materials._save_selection(db, task, run, config, search.source, edition, headline, photos, theme=theme)
        if min(deadline_ms, state["worker_until_ms"]) <= now_ms():
            raise OccurrenceStopped("MATERIAL_PROBE_EXPIRED")
        snapshot["topic_novelty"] = {**decision, "channel_id": task.channel_id}
        if consumer:
            snapshot["buffer_search"] = {"task_id": consumer.id, "query": search.queries[0]}
            snapshot["topic_novelty"]["policy_epoch"] = owner.policy_epoch
            db.flush()
            if not _buffer_bind(db, consumer, snapshot, _ready_probe(search), now):
                raise OccurrenceStopped("MATERIAL_PROBE_STALE")
            work.close(owner, {**state, "attempts": attempts}, "ready", now_ms())
        materials._finish(run)
        trace = json.loads(run.trace_json or "{}")
        outcome = {"result": {"catalogue_attempts": attempts, "material_selection": snapshot, "topic_novelty": decision}}
        if bindings:
            outcome["private_material_asset_binding"] = bindings
        if not consumer:
            if not search.first and len(queries) == 1:
                snapshot["source_search"] = {"query": queries[0], "actor_id": task.created_by}
            state.pop("active_topic_index", None)
            outcome["material_probe_state"] = {**state, "status": "closed", "result": "ready", "attempts": attempts}
        run.trace_json = json.dumps({**trace, **outcome})
    db.commit()
    return True


def _stop(work, code):
    db = work.db
    _, consumer, owner, state = work.rows(lock=True)
    stamp = now_ms()
    if (not owner or state.get("fence") != work.fence or state.get("status") != "active"
            or state["worker_until_ms"] <= stamp < state["occurrence_expires_at_ms"]):
        db.rollback()
        return
    if consumer and owner.active and owner.policy_epoch == state["occurrence"]["policy_epoch"]:
        stage = "materials" if code in {INDEX_PENDING, "READY_BUFFER_TOPIC_REPEAT",
                                         "MATERIAL_NO_VERIFIED_SELECTION", FILE_REPEAT} else shortage_stage(code)
        buffer.record_shortage(db, work.tenant, consumer.id, code, stage=stage, now=datetime.now(UTC))
        if owner.last_shortage:
            owner.last_shortage = {**owner.last_shortage, "attempts": len(state["attempts"])}
            if code in {SOURCE_OVERLOADED, CATALOGUE_BACKOFF}:
                next_reads = [attempt["next_read_at_ms"] for attempt in state["attempts"]
                              if attempt["status"] == code and attempt.get("next_read_at_ms")]
                if next_reads:
                    owner.last_shortage = {**owner.last_shortage, "next_read_at_ms": min(next_reads)}
    work.close(owner, state, code, stamp)
    if not consumer:
        trace = json.loads(owner.trace_json)
        owner.trace_json = json.dumps({**trace, "result": {"catalogue_attempts": state["attempts"]}})
    db.commit()


def _run(work):
    db = work.db
    if not work.claim():
        db.commit()
        return
    db.commit()
    try:
        if work.consumer_id:
            refill.prepare_finished_drafts(db, work.consumer_id, work.tenant)
            db.rollback()  # Read-only preparation context must not outlive its own operation.
            stock_checked = _prepared_stock(work)
            db.commit()
            if stock_checked:
                return
        task, consumer, _, state, config = work.current()
        policy = materials.SelectionPolicy.model_validate(config)
        history = SimpleNamespace(channel_id=task.channel_id, rows=[
            SimpleNamespace(snapshot=item.snapshot) for item in db.scalars(materials._ready(db, task.tenant_id, task.id))])
        actors = [SimpleNamespace(tenant_id=row.tenant_id, created_by=row.created_by)
                  if row else None for row in (task, consumer)]
        image_only = bool(consumer and consumer.mode != "video_autopilot")
        db.commit()
        provider_deadlines = {}
        for ordinal in range(state["ordinal"], len(state["searches"])):
            search = Search(**state["searches"][ordinal])
            _authorize(*actors)
            identity, gate = work.begin(ordinal)
            if identity is None:
                work.advance(ordinal, {"provider": search.source, "query": search.queries[0],
                    "first_topic": search.first, "status": SOURCE_OVERLOADED, "skipped": True, **gate})
                continue
            deadline_ms = gate
            overall_deadline = monotonic() + (deadline_ms - now_ms()) / 1000
            limit = min(overall_deadline, monotonic() + 30)
            if not work.consumer_id and not is_mcp(search.source):
                limit = provider_deadlines.setdefault((search.source, search.phase), limit)
            result, attempt, bindings = _pick(work, policy, identity, deadline_ms, search, history, image_only, limit)
            if result and _finalize(work, ordinal, identity, deadline_ms, search, result, attempt, bindings):
                return
            if attempt["status"] == SOURCE_OVERLOADED:
                _authorize(*actors)
            work.advance(ordinal, attempt)
        _, _, _, state, _ = work.current()
        codes = [attempt["status"] for attempt in state["attempts"]]
        code = "MATERIAL_NO_VERIFIED_SELECTION"
        if codes and all(status in SOURCE_ERRORS or status == CATALOGUE_BACKOFF for status in codes):
            code = codes[-1]
        if FILE_REPEAT in codes:
            code = FILE_REPEAT
        if "topic_repeat" in codes:
            code = "READY_BUFFER_TOPIC_REPEAT"
        if "topic_index_pending" in codes:
            code = INDEX_PENDING
        _stop(work, code)
    except (OccurrenceStopped, PostbridgeError, httpx.HTTPError) as exc:
        db.rollback()
        _stop(work, getattr(exc, "code", "MATERIAL_AUTH_SERVICE_UNAVAILABLE"))


def process_source_run(db, run):
    _run(ActiveOccurrence(db, run.tenant_id, run.agent_task_id, run_id=run.id))


def process_ready_refill(db, task, row, ticket_id):
    tenant, consumer = task.tenant_id, task.id
    settings = buffer.ReadyBufferSettings.model_validate(row.settings)
    try:
        source, _ = refill.configured_source(db, task, settings)
    except (PostbridgeError, ValueError) as exc:
        # Keep a stale/invalid message from closing a later ticket.
        state = row.material_refill or {}
        if state.get("ticket_id") == ticket_id:
            from postbridge.services.material_mcp_context import _ready_row
            locked = _ready_row(db, tenant, consumer, lock=True)
            saved = (locked.material_refill or {}) if locked else {}
            if (locked and locked.active and saved.get("policy_epoch") == locked.policy_epoch
                    and saved.get("status") in {"pending", "active"} and saved.get("ticket_id") == ticket_id
                    and saved["ticket_until_ms"] > now_ms() >= saved.get("worker_until_ms", 0)):
                work = ActiveOccurrence(db, tenant, saved.get("source_task_id"), consumer_id=consumer,
                                        ticket_id=ticket_id)
                work.close(locked, saved, getattr(exc, "code", "MATERIAL_PROBE_STALE"), now_ms())
                db.commit()
        return
    _run(ActiveOccurrence(db, tenant, source.id, consumer_id=consumer, ticket_id=ticket_id))
