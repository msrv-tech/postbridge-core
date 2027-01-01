"""Preserve former object receipts; only reviewed rule sets may produce new objects."""
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
import json
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from postbridge.api.main import app
from postbridge.models.domain import AgentRunOrm, ContentItemOrm, MaterialSelectionOrm, MaterialSelectionUseOrm
from postbridge.services import material_selections as materials
from tests.test_editorial_material_rules import OBJECT_RULES
from tests.test_material_mcp_scheduling import EXAMPLES, hosted, ordinary, ready_database  # noqa: F401
from tests.test_material_selections import task


@pytest.mark.parametrize("mcp", [False, True])
def test_retired_object_input_and_work_rejected_before_provider(ordinary, monkeypatch, mcp):
    db, tenant, _, channel = ordinary
    agent = "/internal/service/agent/tasks"
    headers = {"Authorization": "Bearer fixture-service", "X-Tenant-Id": tenant}
    client = TestClient(app)
    assert find_spec("postbridge.services.material_object_copy") is None
    schedule = task(db, tenant, channel, config={"materials": {
        "request_key": "retired-objects", "source": {"queries": ["published holdings"], "providers": ["the_met"]},
    }})
    config = json.loads(schedule.task_config_json)
    source = config["materials"]["source"]
    source["rules"] = OBJECT_RULES
    if mcp:
        example = EXAMPLES["synthetic-objects"]
        identifier = example["readback"]["source_id"]
        source.update(providers=[identifier], mcp_sources={identifier: example["context_response"]["source_descriptor"]})

    rejected = client.post(agent, headers=headers, json={"channel_id": channel, "mode": "topic_scout",
        "goal_text": "Collection", "created_by": "actor", "task_config": config})
    assert rejected.status_code == 422 and rejected.json()["code"] == materials.OBJECT_REVIEW_REQUIRED

    schedule.task_config_json = json.dumps(config)
    due = datetime.now(UTC) - timedelta(minutes=2)
    schedule.next_run_at = due
    past = AgentRunOrm(id=str(uuid4()), tenant_id=tenant, agent_task_id=schedule.id, channel_id=channel,
        graph_name=materials.SOURCE_GRAPH, status="completed", trigger_type="scheduled", user_request="Historical record")
    snapshot = {"version": past.id, "subject": {"id": "historic-object"}, "provider": source["providers"][0], "frames": []}
    past.trace_json = json.dumps({"result": {"material_selection": snapshot}})
    queued = AgentRunOrm(id=str(uuid4()), tenant_id=tenant, agent_task_id=schedule.id, channel_id=channel,
        graph_name=materials.SOURCE_GRAPH, status="queued", trigger_type="scheduled", user_request="Old request",
        trace_json=json.dumps({"material_request": config["materials"]}))
    db.add_all([past, queued])
    db.flush()
    db.add(MaterialSelectionOrm(id=past.id, tenant_id=tenant, source_task_id=schedule.id, edition_key="historic", snapshot=snapshot))
    db.commit()

    def unexpected(*_args, **_kwargs):
        pytest.fail("A retired object must never authorize, open a catalogue or dispatch")

    monkeypatch.setattr(materials, "_assert_actor", unexpected)
    monkeypatch.setattr(materials, "open_catalogue", unexpected)
    monkeypatch.setattr("postbridge.services.material_mcp_runs.process_source_run", unexpected)
    monkeypatch.setattr("postbridge.workers.tasks.process_agent_material_run.delay", unexpected)
    for endpoint in ("run", "resume"):
        result = client.post(f"{agent}/{schedule.id}/{endpoint}", headers=headers)
        assert result.status_code == 422 and result.json()["code"] == materials.OBJECT_REVIEW_REQUIRED
    assert client.get(agent, headers=headers).json()[0]["task_config"] == config
    assert client.get(f"/internal/service/agent/runs/{past.id}", headers=headers).json()["result"]["material_selection"] == snapshot

    materials.process(db, queued.id)
    assert (queued.status, queued.error_code) == ("failed", materials.OBJECT_REVIEW_REQUIRED)
    occurrence = materials.enqueue(db, schedule.id, tenant, scheduled=True, now=datetime.now(UTC))
    assert (occurrence.status, occurrence.error_code) == ("failed", materials.OBJECT_REVIEW_REQUIRED)
    assert schedule.next_run_at > due
    db.commit()
    assert db.get(MaterialSelectionOrm, past.id).snapshot == snapshot
    assert db.scalar(select(func.count()).select_from(ContentItemOrm)) == 0
    assert db.scalar(select(func.count()).select_from(MaterialSelectionUseOrm)) == 0
