"""Private task ownership is kept within the Hosted service contract."""
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from tests.test_app_public_api import _patch_agent_provider, app, reset_db  # noqa: F401
from tests.test_verified_material_rules import _configuration


@pytest.mark.parametrize("profile", ["legacy", "v2"])
def test_selfhost_material_task_responses_keep_ownership_private(monkeypatch, profile):
    _patch_agent_provider(monkeypatch)
    tenant = str(uuid4())
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "selfhost")
    monkeypatch.setenv("POSTBRIDGE_SELFHOST_TENANT_ID", tenant)
    monkeypatch.setenv("CORE_SERVICE_TOKEN", "selfhost-regression-service")
    app_tasks = "/api/app/agent/tasks"
    private_tasks = "/internal/service/agent/tasks"
    service_headers = {"Authorization": "Bearer selfhost-regression-service", "X-Tenant-Id": tenant}
    actor = "synthetic-material-owner"
    with TestClient(app) as client:
        assert client.post("/api/app/bootstrap", json={"tenant_name": "Local fixture"}).status_code == 200
        channel = client.post("/api/app/channels", json={
            "platform": "postbridge", "kind": "source", "title": "Synthetic collection", "external_id": "pb-fixture",
        })
        assert channel.status_code == 200, channel.text
        source = ({"providers": ["wikimedia_commons"], "queries": ["fixture"], "min_frames": 2, "max_frames": 2}
                  if profile == "legacy" else _configuration("objects")[1])
        body = {
            "channel_id": channel.json()["id"], "mode": "topic_scout", "goal_text": "Collection fixture",
            "autonomy_mode": "draft_approval", "created_by": actor, "schedule_cron": "0 9 * * *",
            "task_config": {"materials": {"request_key": "selfhost-private-owner-fixture", "source": source}},
        }
        if profile == "v2":
            # An existing Hosted MCP schedule can be read from a local database.
            denied = client.post(app_tasks, json=body)
            assert not denied.is_success, denied.text
            assert denied.json()["code"] == "MATERIAL_SCHEDULE_INVALID"
            assert actor not in denied.text
            monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
            created = client.post(private_tasks, headers=service_headers, json=body)
            assert client.get(app_tasks).status_code == 404
            monkeypatch.setenv("POSTBRIDGE_APP_MODE", "selfhost")
        else:
            created = client.post(app_tasks, json=body)
        assert created.status_code == 200, created.text
        assert actor not in created.text
        task_id = created.json()["id"]
        config = created.json()["task_config"]

        denied = client.get(private_tasks, headers={"X-Tenant-Id": tenant})
        assert denied.status_code == 403
        foreign = client.get(private_tasks, headers={**service_headers, "X-Tenant-Id": str(uuid4())})
        assert foreign.status_code == 200 and foreign.json() == []
        private = client.get(private_tasks, headers=service_headers)
        assert private.status_code == 200
        private_row, = private.json()
        assert private_row["material_owner_actor_id"] == actor
        assert private_row["task_config"] == config
        assert private_row["template_hash"]

        response = client.get(app_tasks)
        assert response.status_code == 200
        row, = response.json()
        assert "material_owner_actor_id" not in row
        assert actor not in response.text
        assert row == {key: value for key, value in private_row.items() if key != "material_owner_actor_id"}

        for method, suffix, status in (("POST", "/pause", "paused"), ("POST", "/resume", "active"),
                                       ("DELETE", "", "archived")):
            updated = client.request(method, f"{app_tasks}/{task_id}{suffix}")
            assert updated.status_code == 200, updated.text
            assert updated.json()["status"] == status
            assert updated.json()["task_config"] == config
            assert "material_owner_actor_id" not in updated.json()
            assert actor not in updated.text
