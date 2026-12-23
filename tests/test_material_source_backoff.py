"""Direct catalogue and hosted-source pauses at the ordinary scheduler boundaries."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import json
from time import monotonic

import httpx
import pytest
from sqlalchemy import select

from postbridge.db import SESSION_LOCAL
from postbridge.integrations import material_mcp as wire
from postbridge.integrations.commons_materials import CommonsCatalogue
from postbridge.integrations.material_catalog import CatalogError, CatalogueScope
from postbridge.integrations.open_material_http import CATALOGUE_BACKOFF, PublicCatalogueHTTP
from postbridge.models.domain import AgentRunOrm, AgentTaskOrm, MaterialSelectionOrm
from postbridge.models.ready_release import ReadyReleaseBufferOrm, ReadyReleaseOrm
from postbridge.services import material_mcp_context, material_mcp_runs, material_selections as materials
from postbridge.services import ready_release_buffer as buffer
from postbridge.services.ready_release_refill import run_cycle
from postbridge.services.video_auto_publication import schedule_bridges
from postbridge.workers import video_tasks
from tests.test_material_mcp_scheduling import Bridge, EXAMPLES, _queued, _source, hosted, ordinary, ready_database  # noqa: F401
from tests.test_material_selections import produce_selection, scheduled, selector, setup_catalogue  # noqa: F401
from tests.test_video_autopilot import auto  # noqa: F401
from tests.test_video_bridges import video_bridge
from tests.test_video_post_drafts import ready  # noqa: F401
from tests.test_video_publication import publication  # noqa: F401
from tests.test_video_studio import state  # noqa: F401
from tests.test_material_selections import task, video_config


def _reply(code, identifier, **extra):
    return httpx.Response(503, json={"version": wire.VERSION, "probe_id": identifier, "scope": "source",
                                     "code": code, **extra})


def test_direct_wikimedia_uses_existing_transport_pause_then_independent_source(scheduled, monkeypatch, tmp_path):
    db, tenant, _, _, channel = scheduled
    alternate = setup_catalogue(monkeypatch, "fixture-independent", {"harbour": (1920, "Dublin")})
    original_open = materials.open_catalogue
    src = selector(db, tenant, channel, provider=["wikimedia_commons", "fixture-independent"],
                   queries=["harbour", "warehouse"], place="Dublin")
    calls = []

    def fixture(request):
        calls.append(request)
        return httpx.Response(200, headers={"Retry-After": "125"},
                              json={"error": {"code": "cirrussearch-too-busy-error", "info": "raw upstream"}})

    with httpx.Client(transport=httpx.MockTransport(fixture)) as client:
        @contextmanager
        def catalogue_id(source_id, scope, deadline):
            if source_id == "wikimedia_commons":
                yield CommonsCatalogue(PublicCatalogueHTTP(client, source_id, interval=.01, deadline=deadline,
                                                           backoff=60, state_dir=tmp_path), scope)
            else:
                with original_open(source_id, scope, deadline) as catalogue:
                    yield catalogue

        monkeypatch.setattr(materials, "open_catalogue", catalogue_id)
        run = produce_selection(db, src, "first-issue")
        assert run.status == "completed", run.error_message
        result = json.loads(run.trace_json)["result"]
        attempts = result["catalogue_attempts"]
        assert [(a["provider"], a["status"]) for a in attempts] == [
            ("wikimedia_commons", CATALOGUE_BACKOFF), ("fixture-independent", "ready")]
        assert attempts[0]["next_read_at_ms"] > material_mcp_context.now_ms() + 120_000
        assert result["material_selection"]["provider"] == "fixture-independent"
        assert alternate.queries == ["harbour"]
        with catalogue_id("wikimedia_commons", CatalogueScope(), monotonic() + 2) as commons:
            with pytest.raises(CatalogError) as caught:
                commons.search("previous query")
        assert caught.value.next_read_at_ms == attempts[0]["next_read_at_ms"]
        assert len(calls) == 1
        assert "raw upstream" not in run.trace_json


def test_cirrus_marker_does_not_change_other_catalogue_transport(tmp_path):
    reply = httpx.MockTransport(lambda _: httpx.Response(200, json={"error": {"code": "cirrussearch-too-busy-error"}}))
    with httpx.Client(transport=reply) as client:
        transport = PublicCatalogueHTTP(client, "other-transport", interval=.01, deadline=monotonic() + 2,
                                        backoff=60, state_dir=tmp_path)
        with pytest.raises(CatalogError) as caught:
            transport.json("https://example.test/other")
        assert caught.value.code == "MATERIAL_CATALOG_UNAVAILABLE"
        assert caught.value.next_read_at_ms is None


def _process(run_id):
    with SESSION_LOCAL() as worker:
        materials.process(worker, run_id)
    with SESSION_LOCAL() as receipt:
        return json.loads(receipt.get(AgentRunOrm, run_id).trace_json)["result"]["catalogue_attempts"]


def test_hosted_pause_is_durable_and_scoped_to_the_committed_source_and_revision(ordinary, monkeypatch):
    db, tenant, _, channel = ordinary
    source, first = _source(db, tenant, channel, "objects", queries=["published holdings", "recent catalogue"])
    second = EXAMPLES["synthetic-archive"]["readback"]["source_id"]
    cfg = json.loads(source.task_config_json)
    spec = cfg["materials"]["source"]
    spec["providers"] += [second]
    spec["mcp_sources"][second] = spec["mcp_sources"][first]
    source.task_config_json = json.dumps(cfg)
    db.commit()

    now = material_mcp_context.now_ms()
    clock = [now]
    monkeypatch.setattr(material_mcp_context, "now_ms", lambda: clock[0])
    monkeypatch.setattr(material_mcp_runs, "now_ms", lambda: clock[0])
    bridge = Bridge(monkeypatch, SESSION_LOCAL, "objects")

    def reply(identifier, body, _):
        assert body["op"] == "search"
        if body["source_id"] == first:
            return _reply(wire.SOURCE_OVERLOADED, identifier)
        return httpx.Response(200, json={"version": wire.VERSION, "probe_id": identifier,
                                        "status": "insufficient", "candidates": []})

    bridge.response = reply
    attempts = _process(_queued(db, source))
    assert [(a["provider"], a["status"], a.get("skipped")) for a in attempts] == [
        (first, wire.SOURCE_OVERLOADED, None), (first, wire.SOURCE_OVERLOADED, True),
        (second, "insufficient", None), (second, "insufficient", None)]
    probe_id, outbound, _ = bridge.probes[0]
    assert attempts[0]["probe_id"] == attempts[1]["probe_id"] == probe_id
    assert attempts[0]["next_read_at_ms"] == attempts[1]["next_read_at_ms"] == now + 60_000
    assert [body["source_id"] for _, body, _ in bridge.probes] == [first, second, second]
    with SESSION_LOCAL() as reader:
        assert reader.get(AgentTaskOrm, source.id).material_source_backoff == {
            outbound["source_revision"]: {first: {"probe_id": probe_id, "next_read_at_ms": now + 60_000}},
        }
    clock[0] += 5_000
    resumed = _process(_queued(db, source))
    assert all(a.get("skipped") for a in resumed[:2])
    assert [body["source_id"] for _, body, _ in bridge.probes] == [first, second, second, second, second]

    # Another task, even with the same installation, has its own committed scope.
    different, _ = _source(db, tenant, channel, "objects")
    assert _process(_queued(db, different))[0]["probe_id"] != probe_id
    assert bridge.probes[-1][1]["source_task_id"] == different.id

    # A changed approved descriptor/selection policy gets a different revision.
    db.refresh(source)
    cfg = json.loads(source.task_config_json)
    cfg["materials"]["source"]["queries"].append("different verified query")
    source.task_config_json = json.dumps(cfg)
    db.commit()
    edited = _process(_queued(db, source))
    assert edited[0]["probe_id"] != probe_id and not edited[0].get("skipped")
    db.refresh(source)
    cfg["materials"]["source"]["queries"].pop()
    source.task_config_json = json.dumps(cfg)
    db.commit()
    assert _process(_queued(db, source))[0]["probe_id"] == probe_id

    # The pause expires at an exact half-open boundary and permits a new search.
    clock[0] = now + 60_000
    expired = _process(_queued(db, source))
    assert expired[0]["probe_id"] != probe_id and not expired[0].get("skipped")


def test_hosted_overload_keeps_approved_native_fallback_and_never_reenters_mcp(ordinary, monkeypatch):
    db, tenant, _, channel = ordinary
    source_id = EXAMPLES["synthetic-archive"]["readback"]["source_id"]
    independent = setup_catalogue(monkeypatch, "fixture-builtin", {"published holdings": (1909, "Example City")})
    source, _ = _source(db, tenant, channel, "archive", providers=[source_id, "fixture-builtin"],
                        queries=["published holdings", "backup holdings"])
    run = _queued(db, source)
    bridge = Bridge(monkeypatch, SESSION_LOCAL, "archive")
    bridge.response = lambda identifier, *_: _reply(wire.SOURCE_OVERLOADED, identifier)
    attempts = _process(run)
    assert [a["status"] for a in attempts] == [wire.SOURCE_OVERLOADED, wire.SOURCE_OVERLOADED, "ready"]
    assert attempts[1]["skipped"] and len(bridge.probes) == 1
    assert independent.queries == ["published holdings"]
    assert db.get(MaterialSelectionOrm, run).snapshot["provider"] == "fixture-builtin"
    assert _process(run) == attempts and len(bridge.probes) == 1


def test_ready_refill_reads_the_same_source_pause_without_a_second_probe(publication, hosted, monkeypatch):
    db, tenant, _, _, channels = publication
    for name in ("VIDEO_AI_ENABLED", "VIDEO_SPEECH_ENABLED"):
        monkeypatch.setenv(name, "1")
    monkeypatch.setenv("AI_GATEWAY_BASE_URL", "https://gateway.fixture.test")
    monkeypatch.setenv("AI_GATEWAY_DEFAULT_MODEL", "fixture-text")
    first = video_bridge(db, tenant, channels[0])
    db.commit()
    source, source_id = _source(db, tenant, first.source_channel_id, "archive")
    route, = schedule_bridges(db, tenant, source.channel_id)["items"]
    approval = {"confirmed": True, "caption": "Archive fixture", "bridge_ids": [first.id],
        "expected_bridges": {first.id: route["settings_hash"]}, "language_bridge_ids": {"ru": [first.id]}}
    schedule = task(db, tenant, source.channel_id, config=video_config(source, language="ru",
        auto_publication=approval, production_lead_minutes=5), mode="video_autopilot")
    task_id = schedule.id
    schedule.created_by = "consumer-actor"
    schedule.next_run_at = datetime.now(UTC) + timedelta(hours=1)
    buffer.configure_by_owner(db, tenant, task_id, "consumer-actor", buffer.ReadyBufferSettings(
        horizon=1, max_attempts=1, sources=[{"source_id": source_id, "query": "published holdings"}]))
    db.commit()
    now = datetime.now(UTC)
    clock = [int(now.timestamp() * 1000)]
    monkeypatch.setattr(material_mcp_context, "now_ms", lambda: clock[0])
    monkeypatch.setattr(material_mcp_runs, "now_ms", lambda: clock[0])
    factory = video_tasks.SESSION_LOCAL
    bridge = Bridge(monkeypatch, factory, "archive")
    bridge.response = lambda identifier, *_: _reply(wire.SOURCE_OVERLOADED, identifier)
    source_run = _queued(db, source)
    materials.process(db, source_run)
    db.expire_all()

    def refill(at):
        clock[0] = int(at.timestamp() * 1000)
        with factory() as other_worker:
            deliver = material_mcp_context.dispatch_ticket(other_worker, tenant, task_id, at)
            assert deliver and len(deliver) == 3
            other_worker.commit()
        with factory() as other_worker:
            run_cycle(other_worker, task_id, tenant, now=at, refill_ticket_id=deliver[2])

    refill(now + timedelta(seconds=5))
    with factory() as reader:
        row = reader.get(ReadyReleaseBufferOrm, task_id)
        assert row.material_refill["attempts"][0]["skipped"] is True
        assert row.last_shortage["code"] == wire.SOURCE_OVERLOADED
        assert row.last_shortage["next_read_at_ms"] == int(now.timestamp() * 1000) + 60_000
        assert reader.scalar(select(ReadyReleaseOrm.id)) is None
    assert len(bridge.probes) == 1

    bridge.response = None
    refill(now + timedelta(seconds=66))
    with factory() as reader:
        assert reader.scalar(select(ReadyReleaseOrm.status)) == "materials_ready"
    assert [body["op"] for _, body, _ in bridge.probes] == ["search", "search", "asset", "asset"]



@pytest.mark.parametrize("extra", [{"retry_after": 3}, {"probe_id": "wrong"}, {"scope": "occurrence"}])
def test_untrusted_overload_envelope_cannot_pause_a_source(ordinary, monkeypatch, extra):
    db, tenant, _, channel = ordinary
    source, _ = _source(db, tenant, channel, "archive")
    run = _queued(db, source)
    bridge = Bridge(monkeypatch, SESSION_LOCAL, "archive")
    def reply(identifier, *_):
        envelope = {"version": wire.VERSION, "probe_id": identifier, "scope": "source",
                    "code": wire.SOURCE_OVERLOADED}
        return httpx.Response(503, json={**envelope, **extra})
    bridge.response = reply
    _process(run)
    db.expire_all()
    assert db.get(AgentRunOrm, run).error_code == "MATERIAL_PROBE_INVALID_CONTEXT"
    assert db.get(AgentTaskOrm, source.id).material_source_backoff is None
