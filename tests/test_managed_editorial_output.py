"""One reviewed output set reaches ordinary native media delivery exactly once."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import struct
import subprocess
from types import SimpleNamespace
from uuid import uuid4
import zlib

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from postbridge.api.main import app
from postbridge.db import SESSION_LOCAL
from postbridge.domain.errors import ExternalApiError, PostbridgeError, ValidationError
from postbridge.integrations.telegram.publisher import TelegramPublisher
from postbridge.models.domain import AgentTaskOrm, ContentItemOrm, MediaGenerationJobOrm, PublicationTargetOrm
from postbridge.services import material_selections
from postbridge.services.media_assets import store_media_asset
from postbridge.services.publication_target_executor import PublicationTargetExecutor
from postbridge.services.ready_release_refill import run_cycle
from postbridge.services.video_schedules import utc
from postbridge.workers import tasks
from tests.test_editorial_media_autopublish import _editorial
from tests.test_prepared_editorial_stock import _at_slot
from tests.test_ready_release_buffer import ready_database  # noqa: F401


def _png():
    def chunk(name, body):
        return struct.pack(">I", len(body)) + name + body + struct.pack(">I", zlib.crc32(name + body))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 24, 24, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress((b"\0" + b"\xe8\x32\x45" * 24) * 24)) + chunk(b"IEND", b""))


def _jpeg():
    return subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        "color=navy:s=32x32", "-frames:v", "1", "-threads", "1", "-c:v", "mjpeg", "-f", "image2pipe", "pipe:1"],
        check=True, stdout=subprocess.PIPE).stdout


@pytest.fixture
def hosted(ready_database, monkeypatch):
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    monkeypatch.setenv("SAAS_BASE_URL", "https://saas.example.test")
    monkeypatch.setenv("STATUS_EVENT_WEBHOOK_TOKEN", "synthetic-event")
    monkeypatch.setenv("CORE_SERVICE_TOKEN", "synthetic-managed-service")
    monkeypatch.setattr(material_selections, "_assert_actor", lambda task: None)
    monkeypatch.setattr("postbridge.agent.service.build_topic_researcher", lambda **kw: pytest.fail("No paid authoring"))
    monkeypatch.setattr("postbridge.services.publication_target_executor.decode_publish_credentials_for_platform",
                        lambda *a: SimpleNamespace(bot_token="synthetic-bot"))


def _source(count):
    tenant, task_id, _, content_id, target, _ = _editorial("telegram", with_image=False)
    due = (datetime.now(UTC) + timedelta(minutes=10)).replace(second=0, microsecond=0)
    png = _png()
    pictures = [(png, "image/png")] if count == 1 else [(_jpeg(), "image/jpeg"), (png, "image/png")]
    body = "Fictional dialogue\n\nLamp: Are the blinds awake?" if count == 1 else "First view, then an alternate perspective."
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        task.mode = "topic_scout"
        task.content_item_id = None
        task.max_candidates_per_run = 1
        task.next_run_at = due
        task.task_config_json = json.dumps({**json.loads(task.task_config_json),
            "prepare_original_editorial": True, "search_image_mode": "generate"})
        draft = db.get(ContentItemOrm, content_id)
        draft.author_user_id = task.created_by
        draft.title = "An imagined conversation" if count == 1 else "A finished comparison"
        draft.body_markdown, draft.body_structured_json, draft.language = body, None, "en-GB"
        attachments = [store_media_asset(db, tenant_id=tenant, data=data, content_type=mime, commit=False)
                       for data, mime in pictures]
        draft.media_urls = [asset["url"] for asset in attachments]
        draft.media_url = draft.media_urls[0]
        db.commit()
    return tenant, task_id, content_id, target, due, body, pictures


def _settings(count):
    return {"source_mode": "prepared_editorial", "horizon": 1, "lead_minutes": 30, "enabled": True,
            "actor_user_id": "owner", "managed_output": {"min_images": count, "max_images": count,
                "disclosure_by_language": {"en_US": "Fictional dialogue"} if count == 1 else {}}}


def _request(content_id, due, *, actor="owner"):
    return {"purpose": "editorial_output", "actor_user_id": actor, "artifact_id": str(uuid4()),
            "content_item_id": content_id, "scheduled_for": due.isoformat()}


def _headers(tenant):
    return {"X-Tenant-Id": tenant, "Authorization": "Bearer synthetic-managed-service"}


def _approved(review):
    return {"decision": "approved", "expected_review_hash": review["review_hash"], "actor_user_id": "owner",
            "facts": "no_factual_claims", "rights_and_attribution_confirmed": True}


def _prepare(client, tenant, task, content, due, count):
    headers = _headers(tenant)
    url = f"/internal/service/agent/tasks/{task}/ready-buffer"
    response = client.put(url, headers=headers, json=_settings(count))
    assert response.status_code == 200, response.text
    request = _request(content, due)
    with SESSION_LOCAL() as db:
        assert run_cycle(db, task, tenant) is None
        assert db.scalar(select(MediaGenerationJobOrm.id)) is None
    prepared = client.post(url + "/preparations", headers=headers, json=request)
    assert prepared.status_code == 200, prepared.text
    review = prepared.json()
    assert review["state"] == "awaiting_review"
    assert client.post(url + "/preparations", headers=headers, json=request).json() == review
    status = client.get(url, headers=headers).json()
    assert status["awaiting_review"] == 1 and status["issues_ready"] == 0
    return review, f"{url}/preparations/{review['release_id']}/review"


def _due(tenant, task_id, due, monkeypatch):
    _at_slot(monkeypatch, due)
    return tasks.run_agent_task_task.run(task_id, tenant, due.isoformat())


@pytest.mark.parametrize(("count", "unknown"), [(2, False), (1, False), (2, True)])
def test_reviewed_managed_output_exact_native_telegram_delivery(hosted, monkeypatch, count, unknown):
    tenant, task, content, target, due, text, pictures = _source(count)
    client = TestClient(app)
    review, url = _prepare(client, tenant, task, content, due, count)
    assert [entry["sha256"] for entry in review["output_set"]] == [sha256(data).hexdigest() for data, _ in pictures]
    assert client.get(url, headers=_headers(tenant)).json() == review
    assert client.get(url, headers=_headers(str(uuid4()))).status_code == 404
    assert client.put(url, headers=_headers(tenant), json={**_approved(review), "actor_user_id": "another"}).status_code == 403
    response = client.put(url, headers=_headers(tenant), json=_approved(review))
    assert response.status_code == 200, response.text
    approved = response.json()
    assert approved["state"] == "ready" and approved["decision"] == "approved"
    assert client.put(url, headers=_headers(tenant), json=_approved(review)).json() == approved
    _at_slot(monkeypatch, due)
    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(tasks.run_agent_task_task.run, task, tenant, due.isoformat()) for _ in range(2)]
        accepted, = [result for future in futures if (result := future.result(timeout=10))]
    target_id = accepted["publication_target_id"]
    calls = []

    def bot(method, url, *, data, files, allow_direct_fallback):
        assert method == "POST" and not allow_direct_fallback
        calls.append(url.rsplit("/", 1)[-1])
        if count == 2:
            media = json.loads(data["media"])
            assert [item["media"] for item in media] == ["attach://photo0", "attach://photo1"]
            assert media[0]["caption"] == text and "caption" not in media[1]
            assert [(value[1], value[2]) for value in files.values()] == pictures
            result = [{"message_id": key, "media_group_id": "synthetic-group", "photo": [{"file_id": f"p-{key}"}]}
                      for key in (801, 802)]
            if unknown:
                result[1].pop("media_group_id")
        else:
            assert data["caption"] == text
            assert [(value[1], value[2]) for value in files.values()] == pictures
            result = {"message_id": 801}
        return httpx.Response(200, json={"ok": True, "result": result}, request=httpx.Request("POST", "https://telegram.test"))

    publisher = TelegramPublisher()
    monkeypatch.setattr(publisher, "_request_bot_api", bot)
    with SESSION_LOCAL() as db:
        executor = PublicationTargetExecutor(db, publisher=publisher)
        if unknown:
            with pytest.raises(ExternalApiError) as failure:
                executor.run(target_id)
            assert failure.value.code == "EXTERNAL_API_TELEGRAM_UNKNOWN_RESULT"
        else:
            assert executor.run(target_id) == 1
        assert executor.run(target_id) == 0
        written = db.get(PublicationTargetOrm, target_id)
        assert written.channel_id == target
        assert written.status == ("unknown" if unknown else "published")
        assert written.external_post_id == (None if unknown else "801")
        if count == 2 and not unknown:
            from postbridge.services.publication_delivery_state import text_delivery_state
            assert text_delivery_state(db, target_id)["telegram_album"] == {"media_group_id": "synthetic-group", "message_ids": [801, 802]}
        assert db.scalars(select(PublicationTargetOrm.id)).all() == [target_id]
        assert db.scalar(select(MediaGenerationJobOrm.id)) is None
    assert calls == ["sendMediaGroup" if count == 2 else "sendPhoto"]


@pytest.mark.parametrize("change", ["caption", "actor", "reordered"])
def test_changed_or_revoked_approved_output_cannot_be_dispatched(hosted, monkeypatch, change):
    tenant, task, content, _, due, _, _ = _source(2)
    client = TestClient(app)
    review, url = _prepare(client, tenant, task, content, due, 2)
    response = client.put(url, headers=_headers(tenant), json=_approved(review))
    assert response.status_code == 200, response.text
    with SESSION_LOCAL() as db:
        draft = db.get(ContentItemOrm, content)
        if change == "caption":
            draft.body_markdown += "\nEdited after approval."
        elif change == "reordered":
            draft.media_urls = list(reversed(draft.media_urls))
            draft.media_url = draft.media_urls[0]
        else:
            monkeypatch.setattr(material_selections, "_assert_actor", lambda *_: _revoked())
        db.commit()
    assert "diagnostic" in _due(tenant, task, due, monkeypatch)
    with SESSION_LOCAL() as db:
        assert db.scalar(select(PublicationTargetOrm.id)) is None
        assert db.get(ContentItemOrm, content).status == "draft"


def _revoked():
    raise ValidationError(code="MATERIAL_ACTOR_REVOKED", message="Fixture actor permission revoked")


def test_unreviewed_refill_and_partial_album_cannot_dispatch(hosted, monkeypatch):
    tenant, task, content, _, due, body, _ = _source(2)
    client = TestClient(app)
    headers = _headers(tenant)
    url = f"/internal/service/agent/tasks/{task}/ready-buffer"
    assert client.put(url, headers=headers, json=_settings(2)).status_code == 200
    with SESSION_LOCAL() as db:
        draft = db.get(ContentItemOrm, content)
        complete = draft.media_urls
        draft.media_urls = complete[:1]
        db.commit()
    partial = client.post(url + "/preparations", headers=headers, json=_request(content, due))
    assert partial.status_code == 409 and partial.json()["code"] == "READY_BUFFER_MATERIALS_CHANGED"
    with SESSION_LOCAL() as db:
        draft = db.get(ContentItemOrm, content)
        draft.media_urls = complete
        db.commit()
    initial = client.post(url + "/preparations", headers=headers, json=_request(content, due))
    assert initial.status_code == 200 and initial.json()["state"] == "awaiting_review"
    assert "diagnostic" in _due(tenant, task, due, monkeypatch)
    with SESSION_LOCAL() as db:
        next_due = utc(db.get(AgentTaskOrm, task).next_run_at)
        assert next_due > due
    from postbridge.services import managed_editorial_output
    with SESSION_LOCAL() as db:
        try:
            replenished = managed_editorial_output.stage(db, tenant, task,
                managed_editorial_output.ManagedOutputPreparation.model_validate(_request(content, next_due)),
                now=next_due - timedelta(minutes=5))
            db.commit()
        except PostbridgeError:
            db.rollback()
            raise
        assert replenished["release_id"] != initial.json()["release_id"]
        assert replenished["state"] == "awaiting_review"
        assert db.get(ContentItemOrm, content).body_markdown == body
        assert db.scalar(select(PublicationTargetOrm.id)) is None
        assert db.scalar(select(MediaGenerationJobOrm.id)) is None


def test_output_limits_follow_the_reviewed_native_bridge(hosted):
    tenant, task, _, _, _, _, _ = _source(2)
    url = f"/internal/service/agent/tasks/{task}/ready-buffer"
    response = TestClient(app).put(url, headers=_headers(tenant), json=_settings(3))
    assert response.status_code == 403
    assert response.json()["code"] == "READY_BUFFER_CONSENT_REQUIRED"
    assert TestClient(app).get(url, headers=_headers(tenant)).json()["enabled"] is False


def test_dispatch_rechecks_live_consent_after_bundle_claim(hosted, monkeypatch):
    tenant, task, content, _, due, _, _ = _source(1)
    client = TestClient(app)
    review, url = _prepare(client, tenant, task, content, due, 1)
    assert client.put(url, headers=_headers(tenant), json=_approved(review)).status_code == 200
    accepted = _due(tenant, task, due, monkeypatch)
    target_id = accepted["publication_target_id"]
    monkeypatch.setattr(material_selections, "_assert_actor", lambda *_: _revoked())
    publisher = TelegramPublisher()
    monkeypatch.setattr(publisher, "_request_bot_api", lambda *a, **k: pytest.fail("No provider call after revocation"))
    with SESSION_LOCAL() as db:
        with pytest.raises(ValidationError) as failure:
            PublicationTargetExecutor(db, publisher=publisher).run(target_id)
        assert failure.value.code == "EDITORIAL_MEDIA_CONSENT_REQUIRED"
        assert db.get(PublicationTargetOrm, target_id).external_post_id is None
        assert db.get(ContentItemOrm, content).status == "draft"
