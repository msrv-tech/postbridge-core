"""One scheduled album batch can vet a fresh cold fallback without a second charge."""
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select
from starlette.testclient import TestClient

from postbridge.agent import service
from postbridge.api.main import app
from postbridge.db import get_db_session
from postbridge.models.domain import AgentRunOrm, AgentRunStepOrm, AgentTaskOrm, ContentItemOrm, PublicationTargetOrm
from postbridge.services import editorial_album_index, editorial_photo, material_selections
from postbridge.services.postbridge_workspace_content import _dump_extra
from postbridge.services.topic_novelty import exact_text_digest
from postbridge.workers import tasks, video_tasks
from tests.test_editorial_photo import setup
from tests.test_video_studio import state  # noqa: F401


FIRST = {"headline": "Rearrange a compact writing station",
         "body_markdown": "Clear a continuous route beside the occupied chair."}
SECOND = {"headline": "Light shelves illuminate reading areas",
          "body_markdown": "Choose frosted lighting to reduce glare near books."}
MODEL = "fixture-index"


@pytest.mark.parametrize("scenario", ["ready", "lost_ack", "pending", "membership_revoked", "policy_changed", "lease_expired"])
def test_hosted_scheduled_album_batch(state, monkeypatch, scenario):
    db, tenant, other_tenant, *_ = state
    task, due, destination = setup(state, monkeypatch)
    task_id, channel_id = task.id, task.channel_id
    for name, value in {
        "POSTBRIDGE_APP_MODE": "saas", "SAAS_BASE_URL": "https://saas.fixture.test",
        "CORE_SERVICE_TOKEN": "fixture-service", "STATUS_EVENT_WEBHOOK_TOKEN": "fixture-event",
        "AGENT_LLM_BASE_URL": "https://embedding.fixture.test", "AGENT_LLM_DEFAULT_MODEL": "fixture-text",
        "AGENT_LLM_EMBEDDING_MODEL": MODEL,
    }.items():
        monkeypatch.setenv(name, value)
    prior = ContentItemOrm(id=str(uuid4()), tenant_id=tenant, source_type="postbridge",
        status="published", title="Desk and working seat in an alcove", body_markdown="An unbroken entrance path.",
        body_structured_json=_dump_extra({"live_sync_source_core_channel_id": channel_id}))
    db.add(prior)
    db.commit()
    prior_id = prior.id
    ledgers = []
    monkeypatch.setattr(tasks.publish_agent_run_usage_event_task, "delay", lambda event, *_: ledgers.append(event))
    worker_factory = video_tasks.SESSION_LOCAL
    old_builder = service.build_topic_researcher
    render = editorial_photo.render_layout
    generations, rendering, calls = [], [], []

    def builder(**kwargs):
        generator = old_builder(**kwargs)

        def invoke(context, **callbacks):
            generations.append(True)
            layout = generator.invoke(context, **callbacks)["selected_candidates"][0]["layout"]
            return {**context, "selected_candidates": [{**FIRST, "layout": layout}, {**SECOND, "layout": layout}]}

        return SimpleNamespace(invoke=invoke)

    def unexpected(**_):
        pytest.fail("Hosted album must not use the former single embedding call")

    def counted_render(*args):
        rendering.append(True)
        return render(*args)

    monkeypatch.setattr(service, "build_topic_researcher", builder)
    monkeypatch.setattr(service, "ensure_openai_compatible_provider", lambda _: SimpleNamespace(
        model_name="fixture-text", provider_type="test", embedding_model_name=MODEL, invoke_embedding=unexpected))
    monkeypatch.setattr(editorial_photo, "render_layout", counted_render)

    def core_db():
        with worker_factory() as session:
            yield session

    client = TestClient(app)
    monkeypatch.setitem(app.dependency_overrides, get_db_session, core_db)
    ready = None
    blocked_actor = False
    last_request = None

    def read_context(run_id, batch_id, for_tenant=tenant, token="fixture-service"):
        return client.post(f"/internal/service/agent/tasks/{task_id}/editorial-album-topic-index-context/{run_id}",
                           json={"batch_id": batch_id}, headers={"X-Tenant-Id": for_tenant,
                                                                "Authorization": f"Bearer {token}"})

    def exchange(request):
        nonlocal ready, blocked_actor, last_request
        assert request.url.host == "saas.fixture.test"
        assert request.headers["X-Core-Event-Token"] == "fixture-event"
        payload = json.loads(request.content)
        if request.url.path.endswith("/authorize-material-run"):
            assert payload == {"tenant_id": tenant, "actor_id": "owner"}
            return httpx.Response(403 if blocked_actor else 200)
        assert request.url.path.startswith("/internal/agent/editorial-album-topic-index/")
        assert set(payload) == {"version", "tenant_id", "task_id", "batch_id", "op"}
        run_id = request.url.path.rsplit("/", 1)[-1]
        last_request = (run_id, payload["batch_id"])
        calls.append(payload["op"])
        context = read_context(*last_request)
        assert context.status_code == 200 and context.headers["Cache-Control"] == "no-store", context.text
        assert read_context(*last_request, for_tenant=other_tenant).status_code == 404
        assert read_context(*last_request, token="invalid").status_code == 401
        batch = context.json()["batch"]
        assert context.json()["actor_id"] == "owner" and batch["model"] == MODEL
        assert [row["digest"] for row in batch["entries"]] == [exact_text_digest(row["text"]) for row in batch["entries"]]
        assert [entry["text"].split("\n")[0] for entry in batch["entries"]] == [
            FIRST["headline"], SECOND["headline"], prior.title]
        if payload["op"] == "read":
            assert ready
            return httpx.Response(200, json=ready)
        if scenario == "pending":
            return httpx.Response(200, json={"version": payload["version"], "batch_id": batch["id"],
                                             "status": "pending", "code": "MATERIAL_TOPIC_INDEX_BUDGET_DENIED"})
        ready = {"version": payload["version"], "batch_id": batch["id"], "status": "ready", "model": MODEL,
                 "vectors": [{"digest": row["digest"], "vector": [0, 1] if i == 1 else [1, 0]}
                             for i, row in enumerate(batch["entries"])]}
        if scenario == "membership_revoked":
            blocked_actor = True
        if scenario == "policy_changed":
            with worker_factory() as separate:
                separate.get(AgentTaskOrm, task_id).editorial_instructions = "Changed while indexing"
                separate.commit()
        if scenario == "lease_expired":
            monkeypatch.setattr(editorial_album_index, "now_ms", lambda: batch["deadline_at_ms"] + 1)
        if scenario == "lost_ack":
            raise httpx.ReadTimeout("Lost ACK after saved fixture receipt")
        return httpx.Response(200, json=ready)

    transport = SimpleNamespace(
        Client=lambda **kw: httpx.Client(transport=httpx.MockTransport(exchange), **kw), HTTPError=httpx.HTTPError)
    monkeypatch.setattr(editorial_album_index, "httpx", transport)
    monkeypatch.setattr(material_selections, "httpx", transport)
    failure = scenario in {"membership_revoked", "policy_changed"}
    try:
        result = tasks.run_agent_task_task.run(task_id, tenant, due.isoformat())
        if failure:
            assert result["status"] == "failed"
            assert result["error_code"] == ("MATERIAL_ACTOR_REVOKED" if scenario == "membership_revoked" else "MATERIAL_PROBE_STALE")
        else:
            assert result["status"] == ("completed" if scenario in {"ready", "lost_ack"} else "awaiting_review")
        assert tasks.run_agent_task_task.run(task_id, tenant, due.isoformat()) == {}
        db.expire_all()
        run = db.scalar(select(AgentRunOrm).where(AgentRunOrm.agent_task_id == task_id))
        assert generations == [True] and calls == (["ensure", "read"] if scenario == "lost_ack" else ["ensure"])
        assert last_request and read_context(*last_request).status_code == 404
        receipt, = ledgers
        assert receipt["agent_run"]["id"] == run.id and receipt["agent_run"]["total_tokens"] == 0
        assert db.scalar(select(func.count()).select_from(PublicationTargetOrm)) == int(scenario in {"ready", "lost_ack"})
        if failure:
            assert run.status == "failed" and run.content_item_id is None and not rendering
        else:
            step = db.scalar(select(AgentRunStepOrm).where(AgentRunStepOrm.agent_run_id == run.id,
                                                          AgentRunStepOrm.step_name == "editorial_photo_topic"))
            attempts = json.loads(step.output_json)["attempts"]
            draft = db.get(ContentItemOrm, run.content_item_id)
            if scenario in {"ready", "lost_ack"}:
                assert attempts[0]["reason"] == "semantic_embedding" and attempts[0]["matched_id"] == prior_id
                assert attempts[1]["decision"] == "fresh" and rendering == [True]
                assert draft.title == SECOND["headline"] and len(draft.media_urls) == 2
                assert db.scalar(select(PublicationTargetOrm)).channel_id == destination
            else:
                assert all(row["decision"] == "pending" for row in attempts)
                assert not rendering and draft
    finally:
        client.close()
