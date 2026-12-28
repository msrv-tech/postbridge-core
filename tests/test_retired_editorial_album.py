"""Old editorial album settings remain readable and cannot create work."""

from importlib.util import find_spec
import json
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select

from postbridge.api.main import app
from postbridge.db import SESSION_LOCAL
from postbridge.models.domain import AgentRunOrm, AgentTaskOrm, PublicationPlanOrm, PublicationTargetOrm
from postbridge.services.publication_target_executor import PublicationTargetExecutor
from postbridge.workers import tasks
from tests.test_managed_editorial_output import _headers, _source, hosted, ready_database  # noqa: F401


def test_retired_editorial_album_has_no_writer(hosted, monkeypatch):
    assert find_spec("postbridge.services.editorial_photo") is None
    tenant, task_id, content_id, target_channel, due, *_ = _source(2)
    endpoint = "/internal/service/agent/tasks"
    headers = _headers(tenant)
    code = "VALIDATION_RETIRED_EDITORIAL_ALBUM"
    previous_run, previous_plan, previous_target, pending_target = (str(uuid4()) for _ in range(4))
    with SESSION_LOCAL() as db:
        row = db.get(AgentTaskOrm, task_id)
        config = {"editorial_photo": {"confirmed": True, "minimum_passage_cm": 70}}
        row.task_config_json = json.dumps(config)
        body = {"channel_id": row.channel_id, "mode": row.mode, "goal_text": row.goal_text,
                "schedule_cron": row.schedule_cron, "timezone": row.timezone, "created_by": row.created_by, "task_config": config}
        db.add(AgentRunOrm(id=previous_run, tenant_id=tenant, agent_task_id=task_id, channel_id=row.channel_id,
            graph_name="topic_scout", status="completed", trigger_type="scheduled", content_item_id=content_id))
        db.add(PublicationPlanOrm(id=previous_plan, tenant_id=tenant, content_item_id=content_id,
            strategy="editorial_photo", status="scheduled"))
        db.flush()
        db.add(PublicationTargetOrm(id=previous_target, tenant_id=tenant, publication_plan_id=previous_plan,
            channel_id=target_channel, platform="telegram", status="published", external_post_id="901"))
        db.add(PublicationTargetOrm(id=pending_target, tenant_id=tenant, publication_plan_id=previous_plan,
            channel_id=target_channel, platform="telegram", status="pending"))
        db.commit()

    client = TestClient(app)
    assert client.get(endpoint, headers=headers).json()[0]["task_config"] == config
    for route, payload in ((endpoint, body), (f"{endpoint}/{task_id}/run", None)):
        response = client.post(route, headers=headers, json=payload)
        assert response.status_code == 422 and response.json()["code"] == code, response.text

    assert tasks.run_agent_task_task.run(task_id, tenant, due.isoformat()) == {"diagnostic": code}
    monkeypatch.setattr(tasks, "list_due_agent_tasks", lambda session: [session.get(AgentTaskOrm, task_id)])
    queued = []
    monkeypatch.setattr(tasks.run_agent_task_task, "delay", lambda *args: queued.append(args))
    assert tasks.process_due_agent_tasks_task.run() == 0
    assert queued == []

    with SESSION_LOCAL() as db:
        assert db.scalars(select(AgentRunOrm.id)).all() == [previous_run]
        assert PublicationTargetExecutor(db).run(previous_target) == 0
        assert PublicationTargetExecutor(db).run(pending_target) == 0
        assert db.get(PublicationTargetOrm, previous_target).external_post_id == "901"
        assert db.get(PublicationTargetOrm, pending_target).status == "pending"
    assert client.post(f"{endpoint}/{task_id}/pause", headers=headers).status_code == 200
    rejected = client.post(f"{endpoint}/{task_id}/resume", headers=headers)
    assert rejected.status_code == 422 and rejected.json()["code"] == code
