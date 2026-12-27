"""One committed discovery result per supported editorial occurrence."""

from datetime import UTC, datetime
from hashlib import sha256
import json
from time import monotonic, time
from uuid import NAMESPACE_URL, uuid4, uuid5

from pydantic import ValidationError as SchemaError
from sqlalchemy import select

from postbridge.agent import retrieval
from postbridge.agent.research_providers import read_attempt, require_actor, stopped
from postbridge.agent.research_wire import MAX_CANDIDATES, RESEARCH, VERSION, AttemptRequest, ResearchPolicy
from postbridge.agent.scheduling import next_run_at_from_cron
from postbridge.config import get_settings
from postbridge.domain.errors import ValidationError
from postbridge.infrastructure.public_web import EvidenceUnavailable, read_page
from postbridge.models.domain import AgentRunOrm, AgentRunStepOrm, AgentTaskOrm

OCCURRENCE_STEP = "web_evidence_occurrence"
ATTEMPT_STEP = "web_evidence_attempt"
RUN_MS = 45_000
LEASE_MS = 12_000
SUPPORTED_MODES = {"topic_scout", "post_copilot"}


def _now_ms():
    return int(time() * 1000)


def _utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _hash(value):
    return sha256(json.dumps(value, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


def validate_config(config, *, mode, owner):
    if (mode not in SUPPORTED_MODES or not owner or len(owner) > 128
            or any(key in config for key in ("materials", "editorial_photo", "editorial_media", "editorial_fiction", "editorial_fiction_contract",
                                            "prepare_original_editorial"))):
        raise stopped("INVALID_POLICY", "Choose an owned ordinary editorial task for configured research")
    try:
        policy = ResearchPolicy.model_validate(config[RESEARCH])
    except SchemaError:
        raise stopped("INVALID_POLICY", "Choose ordered reviewed research sources") from None
    local = get_settings().postbridge_app_mode != "saas"
    if any((source == "local:search") != local for source in policy.sources):
        raise stopped("INVALID_POLICY", "Research source is unavailable in this deployment mode")
    return policy


def _revision(task):
    return _hash([task.id, task.tenant_id, task.channel_id, task.created_by, task.mode, task.goal_text,
                  task.editorial_instructions, task.content_item_id, task.schedule_cron, task.timezone,
                  task.autonomy_mode, task.max_candidates_per_run, task.provider_config_id, task.model_name,
                  json.loads(task.task_config_json)])


def _occurrence_id(scope):
    return str(uuid5(NAMESPACE_URL, json.dumps([VERSION, *scope], separators=(",", ":"))))


def enqueue(db, tenant_id, task_id, *, scheduled_for=None, request_key=None):
    task = db.scalar(select(AgentTaskOrm).where(
        AgentTaskOrm.tenant_id == tenant_id, AgentTaskOrm.id == task_id,
    ).with_for_update().execution_options(populate_existing=True))
    if not task or task.status != "active":
        return None
    policy = validate_config(json.loads(task.task_config_json), mode=task.mode, owner=task.created_by)
    now = datetime.now(UTC)
    if scheduled_for is not None:
        due = task.next_run_at
        if due is None or _utc(due) != _utc(scheduled_for) or _utc(due) > now:
            return None
        key = _utc(due).isoformat()
        trigger = "scheduled"
    else:
        if not request_key or not 8 <= len(request_key) <= 80:
            raise stopped("REQUEST_KEY_REQUIRED", "Use an idempotency key to run this research task")
        key = request_key
        trigger = "manual"
    run_id = _occurrence_id((tenant_id, task.channel_id, task.id, trigger, key))
    existing = db.get(AgentRunOrm, run_id)
    if existing is not None:
        return existing
    settings = get_settings()
    run = AgentRunOrm(id=run_id, tenant_id=tenant_id, channel_id=task.channel_id, agent_task_id=task.id,
                      graph_name=task.mode, trigger_type=trigger, status="queued", content_item_id=task.content_item_id,
                      user_request=task.goal_text, topic_definition=task.goal_text if task.mode == "topic_scout" else None)
    db.add(run)
    db.flush()
    state = {
        "task_revision": _revision(task), "deadline_at_ms": _now_ms() + RUN_MS,
        "max_candidates": max(1, min(settings.agent_search_max_results, MAX_CANDIDATES)),
        "query_variants": max(1, min(settings.agent_search_query_variants, 4)),
        "source_count": len(policy.sources),
    }
    db.add(AgentRunStepOrm(id=run_id, agent_run_id=run_id, tenant_id=tenant_id, step_name=OCCURRENCE_STEP,
                           status="pending", input_json=json.dumps(state)))
    if trigger == "scheduled":
        task.next_run_at = next_run_at_from_cron(task.schedule_cron, base=now, timezone=task.timezone)
    db.flush()
    return run


def queued_runs(db):
    return db.execute(select(AgentRunOrm.agent_task_id, AgentRunOrm.id, AgentRunOrm.tenant_id).join(
        AgentRunStepOrm, AgentRunStepOrm.id == AgentRunOrm.id,
    ).where(AgentRunOrm.status == "queued", AgentRunStepOrm.step_name == OCCURRENCE_STEP)
        .order_by(AgentRunOrm.created_at).limit(25)).all()


def _rows(db, run_id, tenant_id, *, lock=False):
    query = select(AgentRunOrm, AgentRunStepOrm).join(
        AgentRunStepOrm, AgentRunStepOrm.id == AgentRunOrm.id,
    ).where(AgentRunOrm.id == run_id, AgentRunOrm.tenant_id == tenant_id,
             AgentRunStepOrm.tenant_id == tenant_id, AgentRunStepOrm.step_name == OCCURRENCE_STEP)
    if lock:
        query = query.with_for_update()
    row = db.execute(query.execution_options(populate_existing=True)).one_or_none()
    if row is None:
        raise stopped("NOT_FOUND", "Research occurrence is unavailable")
    return row


def _task(db, run, state):
    task = db.scalar(select(AgentTaskOrm).where(
        AgentTaskOrm.tenant_id == run.tenant_id, AgentTaskOrm.id == run.agent_task_id,
        AgentTaskOrm.channel_id == run.channel_id, AgentTaskOrm.status == "active",
    ).execution_options(populate_existing=True))
    if task is None or state["task_revision"] != _revision(task):
        raise stopped("STALE", "Research task or its owner changed")
    config = json.loads(task.task_config_json)
    return task, config, validate_config(config, mode=task.mode, owner=task.created_by)


def _attempt_request(run, state, source_id, slot):
    return AttemptRequest(tenant_id=run.tenant_id, task_id=run.agent_task_id, task_revision=state["task_revision"],
                          occurrence_id=run.id, source_id=source_id, query_slot=slot,
                          deadline_at_ms=state["deadline_at_ms"])


def _queries(run, state):
    topic = " ".join((run.user_request or "").split())[:470]
    return retrieval._expand_search_queries(topic, max_variants=state["query_variants"])


def _active(step, reservation, now):
    return (step.status == "pending" and reservation.get("lease_until_ms", 0) > now
            and reservation["deadline_at_ms"] > now)


def read_context(db, tenant_id, operation_id):
    attempt = db.scalar(select(AgentRunStepOrm).where(
        AgentRunStepOrm.id == str(operation_id), AgentRunStepOrm.tenant_id == tenant_id,
        AgentRunStepOrm.step_name == ATTEMPT_STEP, AgentRunStepOrm.status.in_(("pending", "ok")),
    ))
    if attempt is None:
        raise stopped("NOT_FOUND", "Research attempt is unavailable")
    request = AttemptRequest.model_validate_json(attempt.input_json)
    run, step = _rows(db, attempt.agent_run_id, tenant_id)
    state = json.loads(step.input_json)
    if run.status != "queued" or not _active(step, state, _now_ms()):
        raise stopped("STALE", "Research occurrence is no longer active")
    task, _, policy = _task(db, run, state)
    queries = _queries(run, state)
    if (request.query_slot >= len(queries)
            or request.source_id == "local:search" or request.source_id not in policy.sources
            or request != _attempt_request(run, state, request.source_id, request.query_slot)
            or request.operation_id != operation_id):
        raise stopped("STALE", "Research attempt no longer matches the occurrence")
    return {"request": request.model_dump(mode="json"), "operation_id": str(operation_id),
            "actor_user_id": task.created_by, "channel_id": run.channel_id, "query": queries[request.query_slot],
            "source_revision": policy.source_revisions[request.source_id], "max_candidates": state["max_candidates"]}


def _bounds(workspace_policy):
    settings = get_settings()
    return {
        "allowed_domains": set(settings.agent_search_allowed_domains),
        "blocked_domains": set(settings.agent_search_blocked_domains) | {
            value.lower().strip() for value in (workspace_policy.get("blocked_domains") or ()) if isinstance(value, str)
        },
        "blocked_source_types": set(settings.agent_search_blocked_source_types),
        "max_source_age_hours": settings.agent_search_max_source_age_hours,
        "blocked_url_patterns": [
            value for value in (workspace_policy.get("blocked_url_patterns") or ()) if isinstance(value, str)
        ],
    }


def _collect_pages(urls, *, deadline, topic, workspace_policy, source, limit, seed=False):
    filters = _bounds(workspace_policy)
    preferred = {value.lower().strip() for value in (workspace_policy.get("preferred_domains") or ())
                 if isinstance(value, str)}
    budget = min(get_settings().agent_search_fetch_budget, limit)
    collected = {}
    for url in dict.fromkeys(urls[:budget]):
        try:
            page = read_page(url, deadline=deadline, allowed=lambda hop: bool(
                retrieval._apply_source_filters([{"url": hop}], **filters)))
            try:
                content = page.body.decode(page.encoding, errors="replace")
            except LookupError:
                raise EvidenceUnavailable("Unsupported evidence page encoding") from None
        except EvidenceUnavailable:
            continue
        evidence = retrieval.page_source(page.url, content, include_images=False)
        if not evidence["text_excerpt"]:
            continue
        if seed:
            evidence.update(retrieval_score=1.0, retrieval_backend="seed_urls", retrieval_reason="explicit seed url")
        else:
            evidence.update(search_backend=source, search_rank=len(collected) + 1)
        collected.setdefault(page.url, evidence)
    rows = list(collected.values())
    if not seed:
        rows = retrieval._rank_collected_sources(topic, rows, max_results=limit, preferred_domains=preferred)
    return retrieval._apply_source_filters(rows, **filters)


class Discovery:
    def __init__(self, db, run_id, tenant_id, task_id, channel_id):
        self.db, self.run_id, self.tenant_id = db, run_id, tenant_id
        self.task_id, self.channel_id = task_id, channel_id
        self.lease = str(uuid4())
        self.failure_recorded = False

    def _active(self):
        run, step = _rows(self.db, self.run_id, self.tenant_id, lock=True)
        state = json.loads(step.input_json)
        now = _now_ms()
        if run.status != "queued" or state.get("lease") != self.lease or not _active(step, state, now):
            raise stopped("STALE", "Research discovery lease expired")
        state["lease_until_ms"] = min(now + LEASE_MS, state["deadline_at_ms"])
        step.input_json = json.dumps(state)
        return run, step, state

    def _deadline(self, state):
        return monotonic() + (min(state["lease_until_ms"], state["deadline_at_ms"]) - _now_ms()) / 1000

    def _start(self):
        run, step = _rows(self.db, self.run_id, self.tenant_id, lock=True)
        state = json.loads(step.input_json)
        now = _now_ms()
        if (run.agent_task_id != self.task_id or run.channel_id != self.channel_id or run.status != "queued"
                or step.status != "pending" or _active(step, state, now)):
            self.db.rollback()
            return None
        if state["deadline_at_ms"] <= now:
            self._terminal(run, step, "WEB_EVIDENCE_EXPIRED", "Research occurrence expired")
            return None
        state.update(lease=self.lease, lease_until_ms=min(now + LEASE_MS, state["deadline_at_ms"]))
        step.input_json = json.dumps(state)
        self.db.commit()
        return state

    def _attempt(self, source, slot, query):
        run, _, state = self._active()
        _task(self.db, run, state)
        request = _attempt_request(run, state, source, slot)
        operation_id = str(request.operation_id)
        attempt = self.db.get(AgentRunStepOrm, operation_id)
        start = attempt is None
        if start:
            attempt = AgentRunStepOrm(id=operation_id, agent_run_id=run.id, tenant_id=run.tenant_id,
                                      step_name=ATTEMPT_STEP, status="pending", input_json=request.model_dump_json())
            self.db.add(attempt)
        elif (attempt.agent_run_id != run.id or attempt.tenant_id != run.tenant_id
              or attempt.step_name != ATTEMPT_STEP or AttemptRequest.model_validate_json(attempt.input_json) != request):
            raise stopped("STALE", "Stored research attempt differs from this occurrence")
        elif attempt.status == "ok":
            saved = json.loads(attempt.output_json)
            if saved["state"] in {"empty", "unavailable"}:
                self.db.commit()
                return saved["state"], []
        self.db.commit()

        try:
            receipt = read_attempt(request, start=start, query=query, deadline=self._deadline(state),
                                   max_candidates=state["max_candidates"])
            if receipt is None:
                raise stopped("UNKNOWN", "Research outcome could not be verified")
            receipt.assert_bound(request, candidate_limit=state["max_candidates"], now_ms=_now_ms())
        except (ValidationError, ValueError) as exc:
            self._record(request, status="warning", state="unknown" if getattr(exc, "code", None) == "WEB_EVIDENCE_UNKNOWN" else "blocked",
                         outbound="unknown", count=0)
            if isinstance(exc, ValidationError):
                raise
            raise stopped("INVALID_RECEIPT", "Research receipt does not match the saved attempt") from None
        self._record(request, status="ok", state=receipt.state, outbound=receipt.outbound,
                     count=len(receipt.candidates))
        if receipt.state in {"unknown", "blocked"}:
            raise stopped(receipt.state.upper(), "Research could not be safely completed")
        return receipt.state, [candidate.url for candidate in receipt.candidates]

    def _record(self, request, *, status, state, outbound, count):
        run, _, lease = self._active()
        _task(self.db, run, lease)
        attempt = self.db.get(AgentRunStepOrm, str(request.operation_id))
        attempt.status = status
        attempt.completed_at = datetime.now(UTC)
        attempt.output_json = json.dumps({"version": VERSION, "operation_id": str(request.operation_id),
                                          "source_id": request.source_id, "query_slot": request.query_slot,
                                          "state": state, "outbound": outbound, "result_count": count})
        self.db.commit()

    def _pages(self, urls, topic, workspace_policy, source, *, seed=False):
        run, _, state = self._active()
        _task(self.db, run, state)
        self.db.commit()
        return _collect_pages(urls, deadline=self._deadline(state), topic=topic, workspace_policy=workspace_policy,
                              source=source, limit=state["max_candidates"], seed=seed)

    def _reauthorize_result(self, source, slot, query, urls):
        if source == "local:search":
            return
        run, _, state = self._active()
        _task(self.db, run, state)
        request = _attempt_request(run, state, source, slot)
        self.db.commit()
        receipt = read_attempt(request, start=False, query=query, deadline=self._deadline(state),
                               max_candidates=state["max_candidates"])
        if receipt is None or receipt.state != "ready" or [candidate.url for candidate in receipt.candidates] != urls:
            raise stopped("STALE", "Previously verified research is no longer authorized")
        try:
            receipt.assert_bound(request, candidate_limit=state["max_candidates"], now_ms=_now_ms())
        except ValueError:
            raise stopped("STALE", "Previously verified research no longer matches its receipt") from None

    def _resolve(self, run, config, policy, state, workspace_policy):
        topic = run.user_request or ""
        seeds = [value.strip() for value in (config.get("seed_urls") or ()) if isinstance(value, str) and value.strip()]
        if seeds:
            sources = self._pages(seeds, topic, workspace_policy, "seed_urls", seed=True)
            if sources:
                return sources
            raise stopped("INSUFFICIENT", "Configured seed sources could not be verified")
        if not policy.sources:
            return []
        for source in policy.sources:
            for slot, query in enumerate(_queries(run, state)):
                outcome, urls = self._attempt(source, slot, query)
                if outcome == "unavailable":
                    break
                if outcome == "ready":
                    pages = self._pages(urls, topic, workspace_policy, source)
                    if pages:
                        self._reauthorize_result(source, slot, query, urls)
                        return pages
                    raise stopped("INSUFFICIENT", "Search results did not contain usable verified evidence")
        raise stopped("EMPTY", "Configured research sources returned no usable candidates")

    def _terminal(self, run, step, code, message):
        run.status = "failed"
        run.error_code, run.error_message, run.completed_at = code, message, datetime.now(UTC)
        step.status, step.output_json = "error", json.dumps({"code": code})
        self.db.commit()
        self.failure_recorded = True

    def prepare(self, workspace_policy, *, current_policy):
        state = self._start()
        if state is None:
            return None
        try:
            run, _ = _rows(self.db, self.run_id, self.tenant_id)
            task, config, policy = _task(self.db, run, state)
            actor = task.created_by
            self.db.commit()
            # Seeds and explicitly disabled discovery also run under the saved
            # owner's current authority. No provider or DB lock is held here.
            if config.get("seed_urls") or not policy.sources:
                require_actor(self.tenant_id, actor, deadline=self._deadline(state))
            sources = self._resolve(run, config, policy, state, workspace_policy)
            if config.get("seed_urls"):
                _, _, state = self._active()
                self.db.commit()
                require_actor(self.tenant_id, actor, deadline=self._deadline(state))
            run, step, state = self._active()
            _task(self.db, run, state)
            if current_policy() != workspace_policy:
                raise stopped("STALE", "Evidence policy changed during research")
        except ValidationError as error:
            self.db.rollback()
            run, step = _rows(self.db, self.run_id, self.tenant_id, lock=True)
            current = json.loads(step.input_json)
            if step.status == "pending" and run.status == "queued" and current.get("lease") == self.lease:
                self._terminal(run, step, error.code, error.message)
            else:
                self.db.rollback()
            return None
        step.status = "ok"
        step.output_json = json.dumps({"result_count": len(sources)})
        run.status = "running"
        self.db.commit()
        return run, sources
