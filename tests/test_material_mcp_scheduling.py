"""Both material profiles use a committed Core probe and the ordinary picker."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
import json

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import func, select

from postbridge.api.main import app
from postbridge.db import SESSION_LOCAL, get_db_session
from postbridge.integrations import material_mcp as wire
from postbridge.models.domain import (
    AgentRunOrm, AgentTaskOrm, ChannelOrm, MaterialSelectionOrm, MediaAssetOrm, PublicationTargetOrm,
    TenantOrm, VideoAgentExecutionOrm,
)
from postbridge.models.ready_release import ReadyReleaseBufferOrm, ReadyReleaseOrm
from postbridge.services import material_selections as materials, ready_release_buffer as buffer
from postbridge.services.video_auto_publication import schedule_bridges
from postbridge.workers import ready_release_tasks, video_tasks
from tests.test_material_selections import Catalogue, setup_catalogue, task, video_config
from tests.test_ready_release_buffer import ready_database  # noqa: F401
from tests.test_video_autopilot import auto  # noqa: F401
from tests.test_video_bridges import video_bridge
from tests.test_video_post_drafts import ready  # noqa: F401
from tests.test_video_publication import publication  # noqa: F401
from tests.test_video_studio import error, state  # noqa: F401

EXAMPLES = json.loads((Path(__file__).parent / "fixtures/material_mcp_wire_r2.json").read_text())
VERIFIED_OBJECT_RULES = {"version": "material_rules.v2",
    "required_facts": ["record.identity", "title", "object_type", "date.text"], "date_precision": ["range"],
    "group_by": ["record.identity"], "repeat_key": ["record.identity"]}


@pytest.fixture
def hosted(monkeypatch):
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    monkeypatch.setenv("CORE_SERVICE_TOKEN", "fixture-service")
    monkeypatch.setenv("SAAS_BASE_URL", "https://saas.fixture.test")
    monkeypatch.setenv("STATUS_EVENT_WEBHOOK_TOKEN", "fixture-event")


@pytest.fixture
def ordinary(ready_database, hosted):
    with SESSION_LOCAL() as db:
        tenant, other, channel = map(str, (uuid4(), uuid4(), uuid4()))
        db.add_all([TenantOrm(id=tenant, name="Probe"), TenantOrm(id=other, name="Other")])
        db.flush()
        db.add(ChannelOrm(id=channel, tenant_id=tenant, platform="postbridge", kind="source",
                          title="Source", external_id="synthetic-source", status="connected"))
        db.commit()
        yield db, tenant, other, channel


def _source(db, tenant, channel, profile, **updates):
    example = EXAMPLES[f"synthetic-{profile}"]
    source_id = example["readback"]["source_id"]
    descriptor = deepcopy(example["context_response"]["source_descriptor"])
    settings = {"providers": [source_id], "mcp_sources": {source_id: descriptor}, "queries": ["published holdings"]}
    if profile == "objects":
        descriptor["verified_fact_fields"] = VERIFIED_OBJECT_RULES["required_facts"]
        settings.update(rules=VERIFIED_OBJECT_RULES, min_frames=1, max_frames=1)
    else:
        settings.update(places=["Example City"], year_from=1900, year_to=1940, min_frames=2, max_frames=2)
    settings.update(updates)
    return task(db, tenant, channel, config={"materials": {"request_key": str(uuid4()), "source": settings}}), source_id


def _queued(db, source):
    run = materials.enqueue(db, source.id, source.tenant_id, occurrence_key=str(uuid4()))
    db.commit()
    return run.id


class Bridge:
    def __init__(self, monkeypatch, factory, profile):
        self.example = deepcopy(EXAMPLES[f"synthetic-{profile}"])
        self.probes, self.membership = [], []
        self.after_readback = None
        self.response = None
        self.revoked = set()
        self.bad_digest = self.bad_mime = self.bad_signature = self.bad_decode = self.bad_rights = False
        self.client = TestClient(app)

        def session():
            with factory() as db:
                yield db

        monkeypatch.setitem(app.dependency_overrides, get_db_session, session)
        transport = httpx.MockTransport(self.exchange)
        real_client = httpx.Client
        monkeypatch.setattr(wire.httpx, "Client", lambda **kwargs: real_client(transport=transport, **kwargs))

    def context(self, id, identity, *, token="fixture-service", tenant=None):
        path = f"/internal/service/agent/tasks/{identity['source_task_id']}/material-probe-context/{id}"
        return self.client.post(path, headers={"Authorization": f"Bearer {token}",
            "X-Tenant-Id": tenant or identity["tenant_id"]}, json=identity)

    def exchange(self, request):
        assert request.url.host == "saas.fixture.test"
        assert request.headers["X-Core-Event-Token"] == "fixture-event"
        body = json.loads(request.content)
        if request.url.path.endswith("/authorize-material-run"):
            allowed = body["actor_id"] not in self.revoked
            if "stock_source" not in body:
                self.membership.append(body["actor_id"])
            return httpx.Response(200 if allowed else 403, json={"authorized": allowed, "source_authorized": allowed})
        assert request.url.path.startswith("/internal/agent/material-source-probes/")
        id = request.url.path.rsplit("/", 1)[-1]
        assert wire.schema_validator("Probe").is_valid(body)
        identity = {key: value for key, value in body.items() if key not in {"op", "asset_ref", "deadline_at_ms"}}
        assert wire.probe_id(identity) == id
        response = self.context(id, identity)
        assert response.headers["Cache-Control"] == "no-store"
        if response.status_code != 200:
            return httpx.Response(response.status_code, json=response.json())
        context = response.json()
        assert wire.schema_validator("ProbeContextResponse").is_valid(context), context
        assert context["active_probe"]["deadline_at_ms"] == body["deadline_at_ms"]
        self.probes.append((id, body, context))
        if self.after_readback:
            self.after_readback(id, body, context)
        if self.response and (result := self.response(id, body, context)) is not None:
            return result
        candidates = deepcopy(self.example["search_result"]["candidates"])
        if body["op"] == "search":
            for candidate in candidates:
                for file in candidate["files"]:
                    file["media_type"] = "image/png"
                    if self.bad_rights:
                        file["rights_evidence"]["value"] = "https://example.test/mismatched-right"
            return httpx.Response(200, json={"version": wire.VERSION, "probe_id": id, "status": "ok",
                                             "candidates": candidates})
        data, _ = Catalogue({}).download(type("Image", (), {"reference": body["asset_ref"]})())
        if self.bad_signature:
            data = b"invalid image bytes"
        if self.bad_decode:
            data = data[:32]
        return httpx.Response(200, content=data, headers={"Content-Type": "image/jpeg" if self.bad_mime else "image/png",
            "Content-Length": str(len(data)), "X-Material-SHA256": "0" * 64 if self.bad_digest else sha256(data).hexdigest()})


def test_same_committed_object_is_read_back_with_pinned_query_and_reused_for_two_drafts(ordinary, monkeypatch):
    db, tenant, other, channel = ordinary
    source, _ = _source(db, tenant, channel, "objects", first_topic="Brief stays in Core",
                        first_queries=["approved first input"])
    run_id = _queued(db, source)
    bridge = Bridge(monkeypatch, SESSION_LOCAL, "objects")

    def concurrent_readback(id, body, context):
        assert context["approved_query_values"] == {"query": "approved first input", "limit": 6}
        assert "consumer_actor_id" not in context
        assert body["query_slot"] == {"phase": "first", "index": 0}
        if body["op"] == "search":
            with SESSION_LOCAL() as other_worker:
                materials.process(other_worker, run_id)
            wrong = bridge.context(id, {key: body[key] for key in ("version", "tenant_id", "source_task_id",
                "source_revision", "occurrence", "source_id", "query_slot")}, tenant=other)
            assert wrong.status_code == 404

    bridge.after_readback = concurrent_readback
    materials.process(db, run_id)
    db.expire_all()
    run = db.get(AgentRunOrm, run_id)
    assert (run.status, run.error_code) == ("completed", None)
    snapshot = db.get(MaterialSelectionOrm, run_id).snapshot
    assert "subject" not in snapshot
    assert snapshot["verified_materials"]["frame_facts"][0]["facts"]["date.text"] == "ca. 1880–1895"
    assert snapshot["frames"][0]["verified_evidence"]["rights"]["pointer"].endswith("/license")
    assert "asset_ref" not in json.dumps(snapshot)
    assert [body["op"] for _, body, _ in bridge.probes] == ["search", "asset"]
    assert len({id for id, _, _ in bridge.probes}) == 1
    assert bridge.membership == ["actor", "actor"]

    for language in ("ru", "en"):
        # Independent language consumers claim the same verified edition and managed frame.
        draft = task(db, tenant, channel, config={"materials": {"request_key": str(uuid4()),
            "draft": {"source_task_id": source.id, "language": language}}})
        draft_run_id = _queued(db, draft)
        materials.process(db, draft_run_id)
        db.expire_all()
        result = json.loads(db.get(AgentRunOrm, draft_run_id).trace_json)["result"]
        assert result["material_selection"]["version"] == run_id
    materials.process(db, run_id)
    assert len(bridge.probes) == 2


def test_crash_replay_keeps_exact_probe_before_network_and_does_not_repeat_terminal_run(ordinary, monkeypatch):
    db, tenant, _, channel = ordinary
    source, _ = _source(db, tenant, channel, "objects")
    run_id = _queued(db, source)
    bridge = Bridge(monkeypatch, SESSION_LOCAL, "objects")

    def terminate(_, body, __):
        if body["op"] == "search" and len(bridge.probes) == 1:
            raise RuntimeError("Fixture crash after request was sent")

    bridge.after_readback = terminate
    with pytest.raises(RuntimeError, match="Fixture crash"):
        materials.process(db, run_id)
    db.rollback()
    run = db.get(AgentRunOrm, run_id, populate_existing=True)
    trace = json.loads(run.trace_json)
    trace["material_probe_state"]["worker_until_ms"] = 0
    run.trace_json = json.dumps(trace)
    old_identity = bridge.probes[0][:2]
    db.commit()
    materials.process(db, run_id)
    materials.process(db, run_id)
    assert bridge.probes[1][:2] == old_identity
    assert [item[1]["op"] for item in bridge.probes] == ["search", "search", "asset"]
    assert db.scalar(select(func.count()).select_from(MaterialSelectionOrm)) == 1


@pytest.mark.parametrize("failure", ["pause", "revision", "revocation", "digest", "mime", "signature", "decode", "rights"])
def test_failed_final_validation_cannot_store_any_selection_or_file(ordinary, monkeypatch, failure):
    db, tenant, _, channel = ordinary
    source, _ = _source(db, tenant, channel, "objects")
    source_id = source.id
    run_id = _queued(db, source)
    bridge = Bridge(monkeypatch, SESSION_LOCAL, "objects")
    if failure in ("digest", "mime", "signature", "decode", "rights"):
        setattr(bridge, f"bad_{failure}", True)

    def change(_, body, __):
        if body["op"] != "asset":
            return
        if failure == "revocation":
            bridge.revoked.add("actor")
        if failure in ("pause", "revision"):
            with SESSION_LOCAL() as editor:
                current = editor.get(AgentTaskOrm, source_id)
                if failure == "pause":
                    current.status = "paused"
                else:
                    config = json.loads(current.task_config_json)
                    config["materials"]["source"]["queries"] = ["changed query"]
                    current.task_config_json = json.dumps(config)
                editor.commit()

    bridge.after_readback = change
    materials.process(db, run_id)
    db.expire_all()
    failure_code = {"revocation": "MATERIAL_ACTOR_REVOKED", "pause": "MATERIAL_PROBE_STALE",
                    "revision": "MATERIAL_PROBE_STALE"}.get(failure, "MATERIAL_NO_VERIFIED_SELECTION")
    assert db.get(AgentRunOrm, run_id).error_code == failure_code
    assert db.scalar(select(func.count()).select_from(MaterialSelectionOrm)) == 0
    assert db.scalar(select(func.count()).select_from(MediaAssetOrm)) == 0


def test_expired_worker_cannot_commit_a_verified_asset_or_read_back_the_old_probe(ordinary, monkeypatch):
    db, tenant, _, channel = ordinary
    source, _ = _source(db, tenant, channel, "objects")
    run_id = _queued(db, source)
    bridge = Bridge(monkeypatch, SESSION_LOCAL, "objects")

    def expire(id, body, _):
        if body["op"] != "asset":
            return
        with SESSION_LOCAL() as independent:
            run = independent.get(AgentRunOrm, run_id)
            trace = json.loads(run.trace_json)
            trace["material_probe_state"]["occurrence_expires_at_ms"] = 1
            run.trace_json = json.dumps(trace)
            independent.commit()
        identity = {key: value for key, value in body.items() if key not in {"op", "asset_ref", "deadline_at_ms"}}
        assert bridge.context(id, identity).json()["code"] == "MATERIAL_PROBE_EXPIRED"

    bridge.after_readback = expire
    materials.process(db, run_id)
    db.expire_all()
    assert db.get(AgentRunOrm, run_id).error_code == "MATERIAL_PROBE_EXPIRED"
    assert db.scalar(select(func.count()).select_from(MaterialSelectionOrm)) == 0


def test_canonical_object_is_not_saved_by_a_second_task_on_the_same_channel(ordinary, monkeypatch):
    db, tenant, _, channel = ordinary
    first, _ = _source(db, tenant, channel, "objects")
    second, _ = _source(db, tenant, channel, "objects")
    first_run = _queued(db, first)
    second_run = _queued(db, second)
    bridge = Bridge(monkeypatch, SESSION_LOCAL, "objects")
    materials.process(db, first_run)
    materials.process(db, second_run)
    db.expire_all()
    assert db.get(AgentRunOrm, second_run).error_code == "READY_BUFFER_TOPIC_REPEAT"
    assert [body["op"] for _, body, _ in bridge.probes] == ["search", "asset", "search"]
    assert db.scalar(select(func.count()).select_from(MaterialSelectionOrm)) == 1


def test_source_error_falls_back_in_saved_order_while_foreign_readback_has_no_authority(ordinary, monkeypatch):
    db, tenant, _, channel = ordinary
    example_source = EXAMPLES["synthetic-archive"]["readback"]["source_id"]
    builtin = setup_catalogue(monkeypatch, "fixture-builtin", {"published holdings": (1909, "Example City")})
    source, _ = _source(db, tenant, channel, "archive", providers=[example_source, "fixture-builtin"])
    run_id = _queued(db, source)
    bridge = Bridge(monkeypatch, SESSION_LOCAL, "archive")

    def response(id, body, context):
        assert body["op"] == "search"
        assert context["approved_query_values"]["year_from"] == 1900
        return httpx.Response(409, json={"version": wire.VERSION, "probe_id": id, "scope": "source",
                                         "code": "MATERIAL_PROBE_SOURCE_UNRESOLVED"})

    bridge.response = response
    materials.process(db, run_id)
    db.expire_all()
    assert db.get(MaterialSelectionOrm, run_id).snapshot["provider"] == "fixture-builtin"
    assert builtin.queries == ["published holdings"]
    assert len(bridge.probes) == 1


@pytest.mark.parametrize("revoke", [False, True])
def test_ready_ticket_is_durable_and_binds_one_group_to_the_multilingual_producer(publication, hosted, monkeypatch, revoke):
    db, tenant, _, _, channels = publication
    for name, value in {"VIDEO_AI_ENABLED": "1", "VIDEO_SPEECH_ENABLED": "1",
                        "AI_GATEWAY_BASE_URL": "https://gateway.fixture.test",
                        "AI_GATEWAY_DEFAULT_MODEL": "fixture-text",
                        "AI_IMAGE_GENERATION_MODEL": "gemini-2.5-flash-image"}.items():
        monkeypatch.setenv(name, value)
    factory = video_tasks.SESSION_LOCAL
    monkeypatch.setattr(ready_release_tasks, "SESSION_LOCAL", factory)
    first, second = [video_bridge(db, tenant, channel) for channel in channels]
    second.source_channel_id = first.source_channel_id
    db.commit()
    channel = first.source_channel_id
    source, source_id = _source(db, tenant, channel, "archive")
    routes = schedule_bridges(db, tenant, channel)["items"]
    approval = {"confirmed": True, "caption": "Archive fixture", "bridge_ids": [first.id, second.id],
        "expected_bridges": {route["id"]: route["settings_hash"] for route in routes},
        "language_bridge_ids": {"ru": [first.id], "en": [second.id]}}
    schedule = task(db, tenant, channel, config=video_config(source, language="ru",
        variants=[{"language": "en", "voice": "Charon"}], auto_publication=approval,
        production_lead_minutes=5), mode="video_autopilot")
    task_id = schedule.id
    schedule.created_by = "consumer-actor"
    buffer.configure_by_owner(db, tenant, task_id, "consumer-actor", buffer.ReadyBufferSettings(
        horizon=1, max_attempts=1, sources=[{"source_id": source_id, "query": "published holdings"}]))
    db.commit()
    bridge = Bridge(monkeypatch, factory, "archive")
    deliveries = []

    def lost_broker_ack(*args):
        with factory() as independent:
            state = independent.get(ReadyReleaseBufferOrm, task_id).material_refill
            assert state["ticket_id"] == args[2] and state["status"] == "pending"
        deliveries.append(args)
        if len(deliveries) == 1:
            raise RuntimeError("Fixture broker acknowledgement lost")

    monkeypatch.setattr(ready_release_tasks.refill_ready_buffer, "delay", lost_broker_ack)
    ready_release_tasks.refill_ready_buffer.run(task_id, tenant)
    assert bridge.probes == []
    with pytest.raises(RuntimeError, match="Fixture broker"):
        ready_release_tasks.dispatch_ready_buffers.run()
    assert ready_release_tasks.dispatch_ready_buffers.run() == 1
    assert deliveries[0] == deliveries[1]

    def expire_access(id, body, context):
        assert context["source_actor_id"] == "actor"
        assert context["consumer_actor_id"] == "consumer-actor"
        if revoke and body["op"] == "asset":
            bridge.revoked.add("consumer-actor")

    bridge.after_readback = expire_access
    ready_release_tasks.refill_ready_buffer.run(*deliveries[0])
    ready_release_tasks.refill_ready_buffer.run(*deliveries[0])
    db.expire_all()
    row = db.get(ReadyReleaseBufferOrm, task_id)
    assert row.material_refill["status"] == "closed"
    if revoke:
        assert row.last_shortage["code"] == "MATERIAL_ACTOR_REVOKED"
        assert db.scalar(select(func.count()).select_from(ReadyReleaseOrm)) == 0
        assert db.scalar(select(func.count()).select_from(MaterialSelectionOrm)) == 0
        return
    assert [body["op"] for _, body, _ in bridge.probes] == ["search", "asset", "asset"]
    item = db.scalar(select(ReadyReleaseOrm).where(ReadyReleaseOrm.task_id == task_id))
    assert item.status == "materials_ready"
    snapshot = db.get(MaterialSelectionOrm, item.material["evidence_id"]).snapshot
    assert snapshot["year"] == 1936 and snapshot["place"] == "Example City"
    assert len(snapshot["frames"]) == 2 and len({frame["sha256"] for frame in snapshot["frames"]}) == 2

    # Recreate a verified selection saved by a prior picker before it was bound.
    db.delete(item)
    row.next_refill_at = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()
    assert ready_release_tasks.dispatch_ready_buffers.run() == 1
    assert deliveries[2][2] != deliveries[0][2]
    ready_release_tasks.refill_ready_buffer.run(*deliveries[0])
    ready_release_tasks.refill_ready_buffer.run(*deliveries[2])
    db.expire_all()
    item = db.scalar(select(ReadyReleaseOrm).where(ReadyReleaseOrm.task_id == task_id))
    assert item.status == "materials_ready" and item.material["evidence_id"] == snapshot["version"]
    assert len(bridge.probes) == 3

    db.get(ReadyReleaseBufferOrm, task_id).next_refill_at = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()
    assert ready_release_tasks.dispatch_ready_buffers.run() == 1
    ready_release_tasks.refill_ready_buffer.run(*deliveries[3])
    db.expire_all()
    db.refresh(item)
    assert item.status == "preparing"
    execution = db.get(VideoAgentExecutionOrm, item.issue["production_receipt"]["run_id"])
    production = execution.input_snapshot
    assert [production["video"]["language"], production["variants"][0]["language"]] == ["ru", "en"]
    assert production["material_selection"] == snapshot
    assert len(bridge.probes) == 3
    assert db.scalar(select(func.count()).select_from(PublicationTargetOrm)) == 0


def test_legacy_config_omits_descriptor_and_self_host_rejects_mcp(ordinary, monkeypatch):
    db, tenant, _, channel = ordinary
    setup_catalogue(monkeypatch, "fixture-builtin", {})
    source = task(db, tenant, channel, config={"materials": {"request_key": str(uuid4()),
        "source": {"providers": ["fixture-builtin"], "queries": ["fixture"]}}})
    assert "mcp_sources" not in json.loads(source.task_config_json)["materials"]["source"]
    with error("MATERIAL_SCHEDULE_INVALID"):
        _source(db, tenant, channel, "objects", first_topic="Needs explicit saved query")
    db.rollback()
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "selfhost")
    with error("MATERIAL_SCHEDULE_INVALID"):
        _source(db, tenant, channel, "objects")
