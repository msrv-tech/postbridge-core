"""Saved scene schedules remain visible and cannot open paid or publishing work."""

from importlib.util import find_spec
import json
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select

from postbridge.api.main import app
from postbridge.db import SESSION_LOCAL
from postbridge.models.domain import AgentRunOrm, AgentTaskOrm, PublicationPlanOrm, PublicationTargetOrm
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.services import prepared_editorial_stock
from postbridge.services.publication_target_executor import PublicationTargetExecutor
from postbridge.workers import tasks
from tests.test_managed_editorial_output import _headers, _source, hosted, ready_database  # noqa: F401


def test_retired_scene_cannot_resume_run_or_enqueue_and_retains_history(hosted, monkeypatch):
    assert find_spec("postbridge.services.editorial_fiction") is None
    tenant, task_id, content_id, target_channel, due, *_ = _source(1)
    endpoint = "/internal/service/agent/tasks"
    headers = _headers(tenant)
    code = "VALIDATION_RETIRED_EDITORIAL_FICTION"
    prior_run, prior_plan, prior_target = (str(uuid4()) for _ in range(3))
    with SESSION_LOCAL() as db:
        row = db.get(AgentTaskOrm, task_id)
        config = {**json.loads(row.task_config_json), "editorial_fiction": {"version": "reviewed_scenes_v1"}}
        row.task_config_json = json.dumps(config)
        body = {"channel_id": row.channel_id, "mode": row.mode, "goal_text": row.goal_text, "created_by": row.created_by,
                "schedule_cron": row.schedule_cron, "timezone": row.timezone, "task_config": config}
        db.add(AgentRunOrm(id=prior_run, tenant_id=tenant, agent_task_id=task_id, channel_id=row.channel_id,
            graph_name="topic_scout", status="completed", trigger_type="scheduled", content_item_id=content_id))
        db.add(PublicationPlanOrm(id=prior_plan, tenant_id=tenant, content_item_id=content_id,
            strategy="editorial_media", status="scheduled"))
        db.flush()
        db.add(PublicationTargetOrm(id=prior_target, tenant_id=tenant, publication_plan_id=prior_plan,
            channel_id=target_channel, platform="telegram", status="published", external_post_id="901"))
        db.commit()

    client = TestClient(app)
    assert client.get(endpoint, headers=headers).json()[0]["task_config"] == config
    for route, payload in ((endpoint, body), (f"{endpoint}/{task_id}/run", None)):
        response = client.post(route, headers=headers, json=payload)
        assert response.status_code == 422 and response.json()["code"] == code, response.text

    assert tasks.run_agent_task_task.run(task_id, tenant, due.isoformat()) == {"diagnostic": code}
    monkeypatch.setattr(tasks, "list_due_agent_tasks", lambda session: [session.get(AgentTaskOrm, task_id)])
    queued = []
    monkeypatch.setattr(tasks.run_agent_task_task, "delay", lambda *args, **kwargs: queued.append(args))
    assert tasks.process_due_agent_tasks_task.run() == 0
    assert not queued

    with SESSION_LOCAL() as db:
        loaded = db.get(AgentTaskOrm, task_id)
        assert prepared_editorial_stock.stage_or_observe(db, loaded, None, due) is None
        assert db.scalars(select(AgentRunOrm.id)).all() == [prior_run]
        assert db.scalars(select(PublicationTargetOrm.id)).all() == [prior_target]
        assert db.scalar(select(ReadyReleaseOrm.id)) is None
        assert PublicationTargetExecutor(db).run(prior_target) == 0
        assert db.get(PublicationTargetOrm, prior_target).external_post_id == "901"

    assert client.post(f"{endpoint}/{task_id}/pause", headers=headers).status_code == 200
    rejected = client.post(f"{endpoint}/{task_id}/resume", headers=headers)
    assert rejected.status_code == 422 and rejected.json()["code"] == code, rejected.text
