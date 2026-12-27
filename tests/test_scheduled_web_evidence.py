"""Research occurrence and two ordinary editorial entry points without live egress."""

from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from postbridge.agent import research, retrieval
from postbridge.agent.operations import post, topics
from postbridge.agent.research_wire import AttemptReceipt, Candidate
from postbridge.agent.storage import create_agent_task
from postbridge.api.agent_internal import _run_step_public_dict
from postbridge.domain.errors import ValidationError
from postbridge.infrastructure import public_web
from postbridge.models.domain import AgentRunOrm, AgentRunStepOrm, ChannelOrm
from tests.test_video_studio import state  # noqa: F401


@pytest.fixture
def editor(state, monkeypatch):
    db, tenant, other, *_ = state
    channel = str(uuid4())
    db.add(ChannelOrm(id=channel, tenant_id=tenant, platform="postbridge",
                      kind="source", title="Research fixture", external_id=channel, status="connected"))
    db.commit()
    monkeypatch.setenv("AGENT_SEARCH_QUERY_VARIANTS", "1")
    return db, tenant, other, channel


def _task(editor, research_config, *, mode="topic_scout", seed=None):
    db, tenant, _, channel = editor
    body = {"research": research_config}
    if seed:
        body["seed_urls"] = [seed]
    task = create_agent_task(db, tenant_id=tenant, channel_id=channel, mode=mode, goal_text="Urban gardens",
                             editorial_instructions=None, schedule_cron="*/5 * * * *", timezone="UTC",
                             max_candidates_per_run=2, autonomy_mode="draft_approval", provider_config_id=None,
                             model_name=None, content_item_id=None, task_config=body, created_by="fixture-editor")
    task.next_run_at = datetime.now(UTC) - timedelta(minutes=1)
    db.commit()
    return task


def _discovery(editor, task, run_id):
    db, tenant, _, channel = editor
    return research.Discovery(db, run_id, tenant, task, channel)


def _hosted():
    sources = [f"mcp:{uuid4()}", f"mcp:{uuid4()}"]
    return sources, {"sources": sources, "source_revisions": dict.fromkeys(sources, "1" * 64)}


@pytest.mark.parametrize("entry", ["topics", "post"])
def test_scoped_hosted_fallback_and_normal_entrypoints(editor, monkeypatch, entry):
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    sources, config = _hosted()
    task = _task(editor, config, mode="topic_scout" if entry == "topics" else "post_copilot")
    db, tenant, other, channel = editor
    original_due, tid = task.next_run_at, task.id
    run = research.enqueue(db, tenant, tid, scheduled_for=original_due)
    db.commit()
    rid = run.id
    assert research.enqueue(db, tenant, tid, scheduled_for=original_due) is None
    db.rollback()
    calls = []

    def provider(request, *, start, query, **_kw):
        assert not db.in_transaction()
        operation = request.operation_id
        if start:
            with sessionmaker(bind=db.get_bind())() as callback:
                context = research.read_context(callback, tenant, operation)
                assert context["actor_user_id"] == "fixture-editor" and context["query"] == query == "Urban gardens"
                assert context["request"]["occurrence_id"] == rid
                assert context["source_revision"] == "1" * 64
                with pytest.raises(ValidationError, match="unavailable"):
                    research.read_context(callback, other, operation)
        calls.append((request.source_id, operation, start))
        has_candidates = request.source_id == sources[1]
        return AttemptReceipt(operation_id=operation, source_id=request.source_id, query_slot=request.query_slot,
                              state="ready" if has_candidates else "empty", outbound="confirmed",
                              candidates=[Candidate(url="https://gardens.example/archive")] if has_candidates else [])

    monkeypatch.setattr(research, "read_attempt", provider)
    monkeypatch.setattr(research, "read_page", lambda url, **kw: public_web.PublicPage(
        url, "utf-8", b"<title>Urban gardens</title><article>Data from a public archive.</article>"))
    monkeypatch.setattr(retrieval, "search_sources", lambda *_a, **_kw: pytest.fail("Legacy search ran"))
    result, pages = _discovery(editor, tid, rid).prepare({}, current_policy=dict)
    assert result.id == rid and result.status == "running"
    assert [page["url"] for page in pages] == ["https://gardens.example/archive"]
    assert [provider for provider, _, _ in calls] == [sources[0], sources[1], sources[1]]
    assert calls[1][1] == calls[2][1] and [start for _, _, start in calls] == [True, True, False]
    stored = db.scalars(select(AgentRunStepOrm).where(AgentRunStepOrm.agent_run_id == rid)).all()
    assert len(stored) == 3 and all(_run_step_public_dict(row)["input"] == {} for row in stored)
    for row in stored:
        assert "Urban gardens" not in row.output_json and "gardens.example" not in row.output_json
    assert _discovery(editor, tid, rid).prepare({}, current_policy=dict) is None

    arguments = {"session": db, "max_candidates": 2}
    workflow = topics.make_topic_operations(**arguments) if entry == "topics" else post.make_post_operations(session=db)
    runtime_state = {"tenant_id": tenant, "channel_id": channel, "user_request": "Urban gardens",
                     "resolved_research_sources": pages}
    runtime_state.update(workflow["load_context"](runtime_state))
    source_package = workflow["sources"](runtime_state)["source_package"]
    assert source_package["primary_sources"] == ["https://gardens.example/archive"]
    assert len(calls) == 3


def test_no_fallback_after_unknown_and_readback_same_committed_id(editor, monkeypatch):
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    sources, config = _hosted()
    task = _task(editor, config)
    db, tenant, _, _ = editor
    run = research.enqueue(db, tenant, task.id, scheduled_for=task.next_run_at)
    tid, rid = task.id, run.id
    db.commit()
    seen = []

    def provider(request, *, start, **_kw):
        seen.append((request.source_id, start))
        return None

    monkeypatch.setattr(research, "read_attempt", provider)
    occurrence = _discovery(editor, tid, rid)
    previous = occurrence._start()
    request = research._attempt_request(db.get(AgentRunOrm, rid), previous, sources[0], 0)
    # First worker committed pre-egress and died before writing a receipt.
    db.add(AgentRunStepOrm(id=str(request.operation_id), tenant_id=tenant, agent_run_id=rid,
                           step_name=research.ATTEMPT_STEP, status="pending", input_json=request.model_dump_json()))
    import json
    row = db.get(AgentRunStepOrm, rid)
    row.input_json = json.dumps({**previous, "lease_until_ms": research._now_ms() - 1})
    db.commit()
    retry = _discovery(editor, tid, rid)
    assert retry.prepare({}, current_policy=dict) is None and retry.failure_recorded
    assert seen == [(sources[0], False)]
    assert db.get(AgentRunOrm, rid).error_code == "WEB_EVIDENCE_UNKNOWN"
    assert retry.prepare({}, current_policy=dict) is None and len(seen) == 1


def test_seed_and_disabled_selfhost_never_open_discovery(editor, monkeypatch):
    db, tenant, _, _ = editor
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "selfhost")
    monkeypatch.setattr(research, "read_attempt", lambda *_a, **_kw: pytest.fail("Unrequested provider attempt"))
    monkeypatch.setattr(research, "read_page", lambda url, **kw: public_web.PublicPage(
        url, "utf-8", b"<title>Explicit notes</title><article>Read the given source.</article>"))
    for config, seed in [({"sources": ["local:search"]}, "https://gardens.example/seed"), ({"sources": []}, None)]:
        task = _task(editor, config, mode="topic_scout", seed=seed)
        run = research.enqueue(db, tenant, task.id, request_key="manual-stable-key")
        tid, rid = task.id, run.id
        db.commit()
        assert research.enqueue(db, tenant, tid, request_key="manual-stable-key").id == rid
        db.commit()
        _, pages = _discovery(editor, tid, rid).prepare({}, current_policy=dict)
        assert [page["url"] for page in pages] == ([seed] if seed else [])


def test_late_config_changes_do_not_reach_provider(editor, monkeypatch):
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    _, config = _hosted()
    task = _task(editor, config)
    db, tenant, _, _ = editor
    run = research.enqueue(db, tenant, task.id, scheduled_for=task.next_run_at)
    tid, rid = task.id, run.id
    task.created_by = "different-owner"
    db.commit()
    monkeypatch.setattr(research, "read_attempt", lambda *_a, **_kw: pytest.fail("Stale actor reached provider"))
    assert _discovery(editor, tid, rid).prepare({}, current_policy=dict) is None
    assert db.get(AgentRunOrm, rid).error_code == "WEB_EVIDENCE_STALE"


def test_public_reader_rechecks_scope_for_every_redirect(monkeypatch):
    visited = []

    def request(url, **_kw):
        visited.append(url.host)
        return "https://outside.example/other", None

    monkeypatch.setattr(public_web, "_request", request)
    with pytest.raises(public_web.EvidenceUnavailable, match="outside scope"):
        public_web.read_page("https://gardens.example/archive", deadline=monotonic() + 1,
                             allowed=lambda url: url.startswith("https://gardens.example/"))
    assert visited == ["gardens.example"]


def test_standalone_explicit_operator_backend_uses_typed_path(editor, monkeypatch):
    from postbridge.agent import research_providers

    db, tenant, _, _ = editor
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "selfhost")
    monkeypatch.setenv("AGENT_SEARCH_SEARXNG_BASE_URL", "http://operator-search.example:8080")
    task = _task(editor, {"sources": ["local:search"]})
    occurrence = research.enqueue(db, tenant, task.id, scheduled_for=task.next_run_at)
    tid, rid = task.id, occurrence.id
    db.commit()
    observed = []

    def request(method, uri, *, params, **_kw):
        assert not db.in_transaction()
        observed.append((method, uri, params["q"]))
        return 200, {"results": [{"url": "https://gardens.example/archive"}]}

    monkeypatch.setattr(research_providers, "_request", request)
    monkeypatch.setattr(research, "read_page", lambda url, **kw: public_web.PublicPage(
        url, "utf-8", b"<title>Gardens</title><article>National archive provides the dates.</article>"))
    monkeypatch.setattr(retrieval, "search_sources", lambda *_a, **_kw: pytest.fail("Legacy search ran"))
    _, pages = _discovery(editor, tid, rid).prepare({}, current_policy=dict)
    assert [page["search_backend"] for page in pages] == ["local:search"]
    assert observed == [("GET", "http://operator-search.example:8080/search", "Urban gardens")]
