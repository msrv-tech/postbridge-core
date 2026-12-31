"""Owner-authorized prepared video in the regular run, review and slot routes."""

import base64
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import func, select

from postbridge.api.main import app
from postbridge.db import get_db_session
from postbridge.models.domain import (
    AgentRunOrm, PublicationPlanOrm, PublicationTargetOrm, VideoAgentExecutionOrm,
    VideoProductionJobOrm, VideoPublicationApprovalOrm, VideoRevisionOrm,
)
from postbridge.models.ready_release import ReadyReleaseBufferOrm, ReadyReleaseOrm
from postbridge.services import ready_release_buffer as buffer, video_auto_publication, video_autopilot
from postbridge.services.ready_release_handoff import approve_video_claim, read_video_claim
from postbridge.services.ready_release_refill import prepare_finished_drafts, run_cycle
from postbridge.services.video_schedules import enqueue_video_agent_run, synchronize_video_agent_runs
from postbridge.workers import video_batch_tasks, video_schedule_tasks, video_tasks
from tests.test_material_selections import Catalogue, task
from tests.test_ready_release_runtime import _run_video
from tests.test_ready_release_buffer import ready_database  # noqa: F401
from tests.test_video_autopilot import auto  # noqa: F401
from tests.test_video_bridges import video_bridge
from tests.test_video_post_drafts import ready  # noqa: F401
from tests.test_video_publication import publication  # noqa: F401
from tests.test_video_speech import speech  # noqa: F401
from tests.test_video_studio import error, state  # noqa: F401


@pytest.fixture
def stock(speech, publication, monkeypatch):
    db, tenant, foreign, ordinary_post, destinations = publication
    factory = video_tasks.SESSION_LOCAL
    monkeypatch.setattr(video_batch_tasks, "SESSION_LOCAL", factory)
    monkeypatch.setattr(video_schedule_tasks, "SESSION_LOCAL", factory)
    for key, value in {"CORE_SERVICE_TOKEN": "fixture-stock-service", "POSTBRIDGE_APP_MODE": "saas",
                       "SAAS_BASE_URL": "https://saas.fixture.test",
                       "STATUS_EVENT_WEBHOOK_TOKEN": "fixture-stock-event",
                       "AI_GATEWAY_BASE_URL": "https://gitsell.tech/api/v1",
                       "AI_GATEWAY_API_KEY": "fixture-stock-gateway"}.items():
        monkeypatch.setenv(key, value)

    def test_db():
        with factory() as worker:
            yield worker

    monkeypatch.setitem(app.dependency_overrides, get_db_session, test_db)
    memberships, grants, providers = set(), [], []
    parent_client = httpx.Client

    drawings = Catalogue({})

    def exchange(request):
        assert request.method == "POST"
        path = request.url.path
        payload = json.loads(request.content)
        if request.url.host == "gitsell.tech":
            assert path == "/api/v1/bounded/images/generations"
            assert request.headers["Authorization"] == "Bearer fixture-stock-gateway"
            assert (payload["model"], payload["n"], payload["response_format"]) == (
                "gemini-2.5-flash-image", 1, "b64_json",
            )
            assert 0 < payload["max_units"] <= 1000
            key = request.headers["X-Correlation-Id"]
            assert key.startswith("video:") and ":image:" in key
            providers.append(path)
            data, _ = drawings.download(type("Fixture", (), {"reference": key})())
            return httpx.Response(200, json={
                "id": sha256(key.encode()).hexdigest()[:32], "request_key": key, "status": "succeeded", "billed_gt": 2,
                "artifact": {"status": "available", "mime_type": "image/png", "size_bytes": len(data),
                             "sha256": sha256(data).hexdigest()},
                "data": [{"b64_json": base64.b64encode(data).decode(), "mime_type": "image/png"}],
            })

        assert request.url.host == "saas.fixture.test"
        assert request.headers["X-Core-Event-Token"] == "fixture-stock-event"
        assert payload["tenant_id"] == tenant
        if path == "/internal/video/generation-mode/resolve":
            with factory() as worker:
                execution = worker.get(VideoAgentExecutionOrm, payload["execution_id"])
                assert execution is not None and execution.tenant_id == tenant and execution.task_id == payload["task_id"]
                snapshot = execution.input_snapshot
                assert snapshot["media_generation_mode_required"] and snapshot["created_by"] == "actor"
                assert worker.get(AgentRunOrm, execution.id).status == "running"
                fingerprint = sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                                                allow_nan=False).encode()).hexdigest()
                assert payload["input_sha256"] == fingerprint
            if snapshot["created_by"] in memberships:
                return httpx.Response(403)
            return httpx.Response(200, json={"managed": True, "mode": "gemini", "revision": 1})
        if path == "/internal/agent/authorize-material-run":
            assert payload["actor_id"] == "actor"
            return httpx.Response(200 if "actor" not in memberships else 403)
        if path in {"/internal/video/reserve-agent-run", "/internal/video/reserve-batch-item"}:
            grants.append((path, payload))
            return httpx.Response(200, json={"reservation_id": str(uuid4()), "limit_units": 1000})
        if path == "/internal/video/authorize":
            return httpx.Response(200, json={"authorized": True})
        raise AssertionError(path)

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: parent_client(transport=httpx.MockTransport(exchange), **kwargs))
    prior_provider = video_autopilot.gateway_json

    def fake_video(path, body, correlation):
        providers.append(path)
        if path.endswith("/completions"):
            content = json.loads(body["messages"][-1]["content"])
            if "materials" in content:
                scenes = [{"duration_seconds": 5, "caption": f"Studio view {index}",
                           "narration_text": "The object stays still.", "image_prompt": f"An object {index}"}
                          for index in (1, 2)]
                result = {"scenes": scenes,
                          "publication": {"title": "A studio study", "description": "A fictional scene."}}
                return {"usage": {"total_tokens": 3}, "choices": [{"message": {"content": json.dumps(result)}}]}
        return prior_provider(path, body, correlation)

    monkeypatch.setattr(video_autopilot, "gateway_json", fake_video)
    return db, tenant, foreign, ordinary_post, destinations, factory, memberships, grants, providers


def create_schedule(db, tenant, destinations, multilingual):
    first = video_bridge(db, tenant, destinations[0], platform="youtube")
    language = "ru" if multilingual else "en"
    routes = {language: [first.id]}
    if multilingual:
        second = video_bridge(db, tenant, destinations[1], platform="instagram")
        second.source_channel_id = first.source_channel_id
        routes["en"] = [second.id]
    db.commit()
    settings = video_auto_publication.schedule_bridges(db, tenant, first.source_channel_id)["items"]
    policy = {"confirmed": True, "bridge_ids": [id for ids in routes.values() for id in ids],
              "expected_bridges": {route["id"]: route["settings_hash"] for route in settings},
              "language_bridge_ids": routes, "caption": "Synthetic illustration"}
    key = uuid4().hex
    schedule = task(db, tenant, first.source_channel_id, mode="video_autopilot", cron="*/15 * * * *",
        brief="Fictional studio", config={"request_key": key, "auto_publication": policy, "production_lead_minutes": 5,
            "variants": [{"language": "en", "voice": "Charon"}] if multilingual else [],
            "video": {"request_key": key, "brief": "Fictional studio", "mode": "autopilot",
                      "duration_seconds": 10, "narration_enabled": multilingual, "language": language}})
    opens = datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(minutes=5)
    schedule.next_run_at = opens
    db.commit()
    return schedule, opens


def render(factory, tenant, run_id, multilingual):
    if multilingual:
        _run_video(factory, tenant, run_id)
        return
    video_schedule_tasks.prepare_video_agent_run.run(run_id)
    with factory() as db:
        execution = db.get(VideoAgentExecutionOrm, run_id)
        revision = db.scalar(select(VideoRevisionOrm).where(
            VideoRevisionOrm.project_id == execution.project_id, VideoRevisionOrm.version == 1))
        job = db.scalar(select(VideoProductionJobOrm).where(VideoProductionJobOrm.revision_id == revision.id))
        video_tasks.process_video_job.run(job.id)
        db.expire_all()
        synchronize_video_agent_runs(db)
        db.commit()


@pytest.mark.parametrize("multilingual", [False, True])
def test_prepared_run_review_provenance_and_existing_claim(stock, multilingual):
    db, tenant, foreign, ordinary_post, destinations, factory, memberships, grants, providers = stock
    schedule, opens = create_schedule(db, tenant, destinations, multilingual)
    client = TestClient(app)
    prefix = f"/internal/service/agent/tasks/{schedule.id}"
    headers = {"Authorization": "Bearer fixture-stock-service", "X-Tenant-Id": tenant}
    config = {"enabled": True, "source_mode": "prepared_video", "horizon": 1, "actor_user_id": "actor"}
    assert client.put(prefix + "/ready-buffer", headers=headers, json={**config, "horizon": True}).status_code == 422
    assert client.put(prefix + "/ready-buffer", headers=headers, json=config).status_code == 200
    run_headers = {**headers, "Idempotency-Key": "prepared-demo-0001"}
    intent = {"purpose": "ready_buffer", "actor_user_id": "actor"}
    first = client.post(prefix + "/ready-buffer/preparations", headers=run_headers, json=intent)
    assert first.status_code == 200, first.text
    run_id = first.json()["run"]["id"]
    release_id = first.json()["run"]["ready_buffer_release_id"]
    assert client.post(prefix + "/ready-buffer/preparations", headers=run_headers, json=intent).json()["run"]["id"] == run_id
    collision = client.post(prefix + "/run", headers=run_headers)
    assert collision.status_code == 409 and collision.json()["code"] == "VIDEO_REQUEST_CONFLICT"
    assert db.get(ReadyReleaseOrm, release_id).status == "preparing"
    assert db.get(VideoAgentExecutionOrm, run_id).input_snapshot["publish_at"] is None
    assert grants == providers == []
    with factory() as observer:
        run_cycle(observer, schedule.id, tenant)
    assert grants == providers == []

    render(factory, tenant, run_id, multilingual)
    db.expire_all()
    assert db.get(AgentRunOrm, run_id).status == "awaiting_review"
    prepare_finished_drafts(db, schedule.id, tenant)
    status = client.get(prefix + "/ready-buffer", headers=headers).json()
    assert status["awaiting_review"] == 1 and status["issues_ready"] == 0
    before = len(providers), len(grants)
    review = prefix + f"/ready-buffer/preparations/{run_id}/review"
    response = client.get(review, headers=headers)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    proof = response.json()
    assert len(proof["outputs"]) == (2 if multilingual else 1), proof
    assert client.get(review, headers={**headers, "X-Tenant-Id": foreign}).status_code == 404
    for output in proof["outputs"]:
        url = f"/internal/service/videos/posts/{output['content_item_id']}/publication"
        provenance = client.get(url + "-provenance", headers=headers)
        assert provenance.json() == {"ready_buffer_release_id": release_id}
        assert provenance.headers["cache-control"] == "no-store"
        assert client.get(url + "-provenance", headers={**headers, "X-Tenant-Id": foreign}).status_code == 404
        proposal = video_auto_publication.auto_approval(db, tenant, run_id, output["content_item_id"])
        denied = client.post(url + "/approve", headers=headers, json=proposal.model_dump(mode="json"))
        assert denied.status_code >= 400 and denied.json()["code"] == "VIDEO_APPROVAL_CONFLICT"
    legacy = f"/internal/service/videos/posts/{ordinary_post}/publication-provenance"
    assert client.get(legacy, headers=headers).json() == {"ready_buffer_release_id": None}
    decision = {"decision": "approved", "expected_review_hash": proof["review_hash"],
                "actor_user_id": "actor", "facts": "no_factual_claims", "rights_and_attribution_confirmed": True}
    assert client.put(review, headers=headers, json={**decision, "expected_review_hash": "0" * 64}).status_code == 409
    memberships.add("actor")
    assert client.put(review, headers=headers, json=decision).status_code == 403
    memberships.clear()
    approved = client.put(review, headers=headers, json=decision)
    assert approved.status_code == 200 and approved.json()["status"] == "ready", approved.text
    assert approved.json()["review_hash"] == proof["review_hash"] and approved.json()["decision"] == "approved"
    assert client.put(review, headers=headers, json=decision).json() == approved.json()
    full = client.post(prefix + "/ready-buffer/preparations",
                       headers={**headers, "Idempotency-Key": "prepared-demo-0002"}, json=intent)
    assert full.status_code == 409 and full.json()["code"] == "READY_BUFFER_FULL"
    assert not db.scalar(select(func.count()).select_from(PublicationPlanOrm))

    enqueue_video_agent_run(db, tenant_id=tenant, task_id=schedule.id, scheduled=True, now=opens)
    db.commit()
    receipt = read_video_claim(db, tenant, schedule.id, release_id, now=opens)
    assert receipt["run_id"] == run_id and receipt["state"] == "pending"
    assert len(receipt["outputs"]) == len(proof["outputs"])
    assert db.get(VideoAgentExecutionOrm, run_id, populate_existing=True).input_snapshot["publish_at"] is None
    accepted = approve_video_claim(db, tenant, schedule.id, release_id, receipt["claim_hash"], now=opens)
    db.commit()
    assert approve_video_claim(db, tenant, schedule.id, release_id, receipt["claim_hash"], now=opens) == accepted
    assert client.put(review, headers=headers, json=decision).json() == approved.json()
    assert client.get(review, headers=headers).json()["status"] == "claimed"
    assert db.scalar(select(func.count()).select_from(VideoPublicationApprovalOrm)) == len(proof["outputs"])
    assert db.scalar(select(func.count()).select_from(PublicationTargetOrm)) == len(proof["outputs"])
    assert (len(providers), len(grants)) == before
    assert db.scalar(select(func.count()).select_from(AgentRunOrm)) == 1


def test_disable_revokes_preparation_and_empty_slots_never_make_another_run(stock):
    db, tenant, _, _, destinations, factory, _, grants, providers = stock
    schedule, opens = create_schedule(db, tenant, destinations, False)
    settings = buffer.PreparedVideoSettings(source_mode="prepared_video", horizon=1)
    buffer.configure_by_owner(db, tenant, schedule.id, "actor", settings)
    db.commit()
    run = enqueue_video_agent_run(db, tenant_id=tenant, task_id=schedule.id, prepared_actor="actor",
                                  occurrence_key="stock-revocation")
    run_id, task_id = run.id, schedule.id
    db.commit()
    with error("VIDEO_SCHEDULE_OVERLAP"):
        enqueue_video_agent_run(db, tenant_id=tenant, task_id=task_id, prepared_actor="actor",
                                occurrence_key="stock-concurrent")
    db.rollback()
    original_epoch = db.get(ReadyReleaseBufferOrm, task_id).policy_epoch
    buffer.configure_by_owner(db, tenant, task_id, "actor", None)
    buffer.configure_by_owner(db, tenant, task_id, "actor", settings)
    db.commit()
    assert db.get(ReadyReleaseBufferOrm, task_id).policy_epoch != original_epoch
    assert enqueue_video_agent_run(db, tenant_id=tenant, task_id=task_id, prepared_actor="actor",
                                  occurrence_key="stock-revocation").id == run_id
    db.commit()
    video_schedule_tasks.prepare_video_agent_run.run(run_id)
    db.expire_all()
    assert db.get(AgentRunOrm, run_id).error_code == "READY_BUFFER_POLICY_CHANGED"
    with factory() as observer:
        run_cycle(observer, task_id, tenant, now=opens)
    enqueue_video_agent_run(db, tenant_id=tenant, task_id=task_id, scheduled=True, now=opens)
    db.commit()
    assert buffer.status(db, tenant, task_id)["last_outcome"]["reason"] == "READY_BUFFER_NO_READY_ISSUE"
    assert db.scalar(select(func.count()).select_from(AgentRunOrm)) == 1
    assert grants == providers == []


def test_descendant_batch_rechecks_current_membership_before_the_first_hold(stock):
    db, tenant, _, _, destinations, _, revoked, grants, providers = stock
    schedule, _ = create_schedule(db, tenant, destinations, True)
    buffer.configure_by_owner(db, tenant, schedule.id, "actor",
                              buffer.PreparedVideoSettings(source_mode="prepared_video", horizon=2))
    run = enqueue_video_agent_run(db, tenant_id=tenant, task_id=schedule.id, prepared_actor="actor",
                                  occurrence_key="stock-children")
    run_id = run.id
    db.commit()
    video_schedule_tasks.prepare_video_agent_run.run(run_id)
    db.expire_all()
    batch_id = db.get(VideoAgentExecutionOrm, run_id).batch_id
    assert batch_id and grants == providers == []
    revoked.add("actor")
    video_batch_tasks.advance_video_batch.run(batch_id)
    from postbridge.models.domain import VideoBatchOrm

    db.expire_all()
    batch = db.get(VideoBatchOrm, batch_id)
    assert (batch.status, batch.error_code) == ("failed", "MATERIAL_ACTOR_REVOKED")
    assert grants == providers == []


def test_concurrent_preparation_replays_one_stock_row_in_postgres(ready_database, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from postbridge.db import SESSION_LOCAL
    from postbridge.models.domain import AgentTaskOrm, ChannelOrm, TenantOrm
    from postbridge.services import prepared_video_stock

    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    monkeypatch.setenv("SAAS_BASE_URL", "https://saas.fixture.test")
    monkeypatch.setenv("STATUS_EVENT_WEBHOOK_TOKEN", "fixture-stock-event")
    monkeypatch.setattr(prepared_video_stock, "_assert_actor", lambda _: None)
    monkeypatch.setattr(prepared_video_stock, "assert_production_route", lambda *_: None)
    tenant, channel, task_id = [str(uuid4()) for _ in range(3)]
    payload = {"request_key": "test-stock-fixture", "production_lead_minutes": 5,
        "video": {"request_key": "test-stock-fixture", "brief": "A story.", "mode": "autopilot"},
        "auto_publication": {"confirmed": True, "bridge_ids": ["reviewed"], "expected_bridges": {"reviewed": "0" * 64},
                             "caption": "Synthetic"}}
    with SESSION_LOCAL() as db:
        db.add(TenantOrm(id=tenant, name="Synthetic stock"))
        db.flush()
        db.add(ChannelOrm(id=channel, tenant_id=tenant, platform="postbridge", kind="source", status="connected",
                          title="Source", external_id="synthetic-stock"))
        db.flush()
        db.add(AgentTaskOrm(id=task_id, tenant_id=tenant, channel_id=channel, mode="video_autopilot",
                             status="active", goal_text="A story.", created_by="actor", schedule_cron="*/15 * * * *",
                             timezone="UTC", next_run_at=datetime.now(UTC), task_config_json=json.dumps(payload)))
        db.flush()
        buffer.configure_by_owner(db, tenant, task_id, "actor",
                                  buffer.PreparedVideoSettings(source_mode="prepared_video", horizon=1))
        db.commit()

    begin = Barrier(2, timeout=5)

    def prepare(_index):
        with SESSION_LOCAL() as db:
            begin.wait()
            run = enqueue_video_agent_run(db, tenant_id=tenant, task_id=task_id, prepared_actor="actor",
                                          occurrence_key="simultaneous-prep")
            run_id = run.id
            db.commit()
            return run_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(prepare, range(2))
    with SESSION_LOCAL() as db:
        assert first == second
        assert db.scalar(select(func.count()).select_from(AgentRunOrm)) == 1
        assert db.scalar(select(func.count()).select_from(ReadyReleaseOrm)) == 1
