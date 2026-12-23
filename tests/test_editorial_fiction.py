"""Reviewed whole scenes use the existing owner, ready-slot and delivery fences."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from threading import Barrier

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from postbridge.api.main import app
from postbridge.db import SESSION_LOCAL
from postbridge.domain.errors import ExternalApiError
from postbridge.domain.models import PostPayload
from postbridge.models.domain import (
    AgentRunOrm, AgentTaskOrm, ContentItemOrm, MediaAssetOrm, MediaGenerationJobOrm,
    PublicationTargetOrm, RenderVariantOrm,
)
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.services import editorial_fiction as fiction, editorial_media, material_selections, ready_release_buffer as buffer
from postbridge.services.media_assets import store_media_asset
from postbridge.services.publication_target_executor import _set_article_media
from postbridge.services.ready_release_refill import run_cycle
from postbridge.services import editorial_album_index
from postbridge.workers import tasks
from tests.test_editorial_media_autopublish import PNG, _editorial
from tests.test_prepared_editorial_stock import _at_slot
from tests.test_ready_release_buffer import ready_database  # noqa: F401


SCENES = {
    "ru": ("Расписание", "Чайник: Можно отложить встречу?\nЧасы: Только на завтра."),
    "en": ("Office plants", "Spiderplant: Can we move the window?\nCactus: Only with wheels."),
}


def _stock(platform, locale):
    tenant, task_id, _, previous, target, _ = _editorial(platform, with_image=False)
    due = (datetime.now(UTC) + timedelta(minutes=10)).replace(second=0, microsecond=0)
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        task.mode = "topic_scout"
        task.content_item_id = None
        task.max_candidates_per_run = 1
        task.next_run_at = due
        title, body = SCENES[locale]
        image = store_media_asset(db, tenant_id=tenant, data=PNG, content_type="image/png", commit=False)
        task.task_config_json = json.dumps({**json.loads(task.task_config_json),
            "prepare_original_editorial": True, "search_image_mode": "generate", "editorial_fiction": {
                "version": fiction.VERSION, "confirmed": True, "locale": locale,
                "scenes": [{"id": name, "title": headline, "body": text, "media_asset_id": image["media_asset_id"],
                            "media_sha256": sha256(PNG).hexdigest()} for name, headline, text in (
                                ("safe", title, body), ("alias", "Quiet" if locale == "en" else "Тишина", body),
                                (
                                    ("next", "Weekend", "Pencil: Can we nap?\nLamp: After sunset.") if locale == "en"
                                    else ("next", "Обед", "Карандаш: Можно отдохнуть?\nЛампа: После заката.")
                                ),
                            )],
            }})
        db.commit()
    return tenant, task_id, previous, target, due


def _cycle(task_id, tenant, now):
    with SESSION_LOCAL() as db:
        return run_cycle(db, task_id, tenant, now=now)


def _settings():
    return {"enabled": True, "source_mode": "prepared_editorial", "horizon": 1, "lead_minutes": 30}


@pytest.fixture
def hosted(ready_database, monkeypatch):
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    monkeypatch.setenv("SAAS_BASE_URL", "https://saas.example.test")
    monkeypatch.setenv("STATUS_EVENT_WEBHOOK_TOKEN", "test-token")
    monkeypatch.setattr(material_selections, "_assert_actor", lambda task: None)
    monkeypatch.setattr("postbridge.agent.service.build_topic_researcher", lambda **kw: pytest.fail("No authoring model"))
    monkeypatch.setattr(tasks.publish_agent_run_usage_event_task, "delay", lambda *a: pytest.fail("No text expense"))


def _own(client, tenant, task_id):
    headers = {"Authorization": "Bearer svc-test-secret", "X-Tenant-Id": tenant}
    path = f"/internal/service/agent/tasks/{task_id}"
    url = f"{path}/ready-buffer"
    approval = client.get(url, headers=headers).json()["fiction_review_hash"]
    assert client.post(f"{path}/run", headers=headers).status_code == 422
    for extra in ({}, {"expected_fiction_review_hash": "0"*64}):
        assert client.put(url, headers=headers, json={**_settings(), "actor_user_id": "owner", **extra}).status_code == 422
    approved = {**_settings(), "expected_fiction_review_hash": approval}
    assert client.put(url, headers=headers, json={**approved, "actor_user_id": "foreign"}).status_code == 403
    response = client.put(url, headers=headers, json={**approved, "actor_user_id": "owner"})
    assert response.status_code == 200 and response.json()["enabled"], response.text
    return approval


def _approved_history(tenant, task_id, content_id, monkeypatch, *, repeat=False, unknown=False):
    monkeypatch.setattr("postbridge.services.topic_novelty._resolve_embedding_provider", lambda *_a, **_kw: (None, "fixture"))
    monkeypatch.setattr(editorial_album_index, "_model", lambda *_: "fixture")
    monkeypatch.setattr(editorial_album_index, "_assert_actor", lambda *_: None)
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        prior = db.get(ContentItemOrm, content_id)
        prior.status = "published"
        db.add(AgentRunOrm(id=content_id, tenant_id=tenant, agent_task_id=task_id, channel_id=task.channel_id,
            graph_name="topic_scout", trigger_type="scheduled", status="completed", content_item_id=content_id))
        db.commit()
    calls = []

    def request(slot, run_id, batch, op):
        calls.append((op, run_id, batch["id"]))
        with SESSION_LOCAL() as other:
            approved = editorial_album_index.context(other, tenant, task_id, run_id, {"batch_id": batch["id"]})
        assert slot["tenant_id"] == tenant and approved["actor_id"] == "owner"
        assert len(approved["batch"]["entries"]) == 3  # Distinct candidate texts plus existing history.
        if unknown or op == "ensure":
            return None
        return {"version": editorial_album_index.VERSION, "batch_id": batch["id"], "status": "ready", "model": "fixture",
                "vectors": [{"digest": entry["digest"], "vector": [1.0, 0.0, 0.0] if repeat else
                             [float(i == j) for j in range(3)]}
                            for i, entry in enumerate(approved["batch"]["entries"])]}

    monkeypatch.setattr(editorial_album_index, "_request", request)
    return calls


def _receipt(db, release_id):
    return db.get(ReadyReleaseOrm, release_id).issue["production_receipt"]


@pytest.mark.parametrize(("platform", "locale"), [("telegram", "ru"), ("max", "en")])
def test_reviewed_scene_is_fresh_with_populated_history_and_one_claim(hosted, monkeypatch, platform, locale):
    tenant, task_id, prior, channel, due = _stock(platform, locale)
    client = TestClient(app)
    approval = _own(client, tenant, task_id)
    calls = _approved_history(tenant, task_id, prior, monkeypatch)
    now = datetime.now(UTC)
    release_id = _cycle(task_id, tenant, now)
    result = tasks.run_agent_task_task.run(task_id, tenant, preparation_id=release_id)
    assert [row[0] for row in calls] == ["ensure", "read"]
    assert calls[0][1:] == calls[1][1:]
    assert result.get("status") == "completed", result
    assert tasks.run_agent_task_task.run(task_id, tenant, preparation_id=release_id) == {}
    content_id = result["content_item_id"]
    assert _cycle(task_id, tenant, now + timedelta(minutes=2)) is None
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        scene = fiction.profile_for(task).scenes[0]
        assert _receipt(db, release_id)["fiction"]["review_hash"] == approval
        assert _receipt(db, release_id)["fiction"]["scene_id"] == scene.id
        assert buffer.status(db, tenant, task_id)["issues_ready"] == 1
    _at_slot(monkeypatch, due)
    gate = Barrier(2)
    def slot():
        gate.wait(5)
        return tasks.run_agent_task_task.run(task_id, tenant, due.isoformat())
    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = [job.result(timeout=10) for job in [workers.submit(slot), workers.submit(slot)]]
    assert sum(bool(result.get("publication_target_id")) for result in outcomes) == 1, outcomes
    with SESSION_LOCAL() as db:
        target = db.scalar(select(PublicationTargetOrm))
        assert target.channel_id == channel
        content = db.get(ContentItemOrm, content_id)
        caption = db.scalar(select(RenderVariantOrm.body_text))
        assert caption.startswith(fiction.LABELS[locale] + "\n\n")
        assert caption == content.body_markdown and caption.endswith(SCENES[locale][1])
        post = PostPayload(content_id, caption, content.media_url, content.media_urls)
        _set_article_media(db, content, post)
        assert editorial_media.verify_scheduled_target(db, target, content, post)
        if platform == "telegram":
            from postbridge.integrations.telegram.publisher import validate_article_media
            assert validate_article_media(post, [content.media_url]) == (["image/png"], caption)
        else:
            from postbridge.integrations.max.publisher import MaxPublisher
            class Sender:
                def _upload_article_image(self, creds, payload, url):
                    assert url == content.media_url
                    return "fixture-token"
            assert MaxPublisher._build_message_body(Sender(), None, post) == {
                "text": caption, "attachments": [{"type": "image", "payload": {"token": "fixture-token"}}]}
        assert db.scalar(select(MediaGenerationJobOrm.id)) is None
        target_id = target.id
        task = db.get(AgentTaskOrm, task_id)
        original_config = task.task_config_json
        changed = json.loads(original_config)
        changed["editorial_fiction"]["scenes"][0]["id"] = "changed"
        task.task_config_json = json.dumps(changed)
        db.flush()
        with pytest.raises(fiction.ValidationError):
            editorial_media.verify_scheduled_target(db, target, content, post)
        task.task_config_json = original_config
        next_due = task.next_run_at
        db.commit()

    publishes = []

    class Publisher:
        def publish_post(self, target_slug, payload, credentials=None):
            publishes.append((target_slug, len(payload.article_media)))
            assert payload.text == caption
            raise ExternalApiError(code="ACK_UNKNOWN", message="Unknown delivery acknowledgement",
                                   source=platform, retryable=True)

    monkeypatch.setattr("postbridge.services.publication_target_executor.get_publisher", lambda _: Publisher())
    with pytest.raises(ExternalApiError):
        tasks.process_publication_target_task.run(target_id)
    assert tasks.process_publication_target_task.run(target_id) == 0
    assert publishes == [("@selected_image" if platform == "telegram" else "-1133", 1)]
    assert tasks.run_agent_task_task.run(task_id, tenant, due.isoformat()) == {}
    second = _cycle(task_id, tenant, next_due - timedelta(seconds=1))
    assert second and second != release_id
    assert tasks.run_agent_task_task.run(task_id, tenant, preparation_id=second)["status"] == "completed"
    with SESSION_LOCAL() as db:
        assert _receipt(db, second)["fiction"]["scene_id"] == "next"
        assert db.scalar(select(PublicationTargetOrm.status)) == "unknown"
    assert len(calls) == 2  # Reuse the previously settled exact texts.


def test_unknown_index_never_dispatches_a_new_batch_or_draft(hosted, monkeypatch):
    tenant, task_id, prior, _, _ = _stock("telegram", "en")
    _own(TestClient(app), tenant, task_id)
    calls = _approved_history(tenant, task_id, prior, monkeypatch, unknown=True)
    release_id = _cycle(task_id, tenant, datetime.now(UTC))
    assert tasks.run_agent_task_task.run(task_id, tenant, preparation_id=release_id) == {
        "diagnostic": "EDITORIAL_FICTION_INDEX_PENDING"}
    assert tasks.run_agent_task_task.run(task_id, tenant, preparation_id=release_id) == {}
    assert [entry[0] for entry in calls] == ["ensure", "read"] and calls[0][1:] == calls[1][1:]
    with SESSION_LOCAL() as db:
        assert db.scalar(select(MediaGenerationJobOrm.id)) is None
        assert db.scalar(select(PublicationTargetOrm.id)) is None
        assert _receipt(db, release_id)["fiction_index"]["state"] == "pending"
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        due = task.next_run_at
    _at_slot(monkeypatch, due)
    assert "publication_target_id" not in tasks.run_agent_task_task.run(task_id, tenant, due.isoformat())
    with SESSION_LOCAL() as db:
        next_due = db.get(AgentTaskOrm, task_id).next_run_at
    second = _cycle(task_id, tenant, next_due - timedelta(seconds=1))
    assert second is not None
    assert tasks.run_agent_task_task.run(task_id, tenant, preparation_id=second) == {
        "diagnostic": "EDITORIAL_FICTION_INDEX_PENDING"}
    assert len(calls) == 2


@pytest.mark.parametrize("failure", ["changed_image_bytes", "foreign_asset", "revoked_actor"])
def test_failed_fiction_admission_opens_no_run_or_expense(hosted, monkeypatch, failure):
    tenant, task_id, _, _, due = _stock("telegram", "en")
    client = TestClient(app)
    if failure == "foreign_asset":
        _, other_task, *_ = _stock("max", "ru")
        with SESSION_LOCAL() as db:
            task, other = db.get(AgentTaskOrm, task_id), db.get(AgentTaskOrm, other_task)
            config = json.loads(task.task_config_json)
            foreign = fiction.profile_for(other).scenes[0]
            config["editorial_fiction"]["scenes"][0]["media_asset_id"] = str(foreign.media_asset_id)
            task.task_config_json = json.dumps(config)
            db.commit()
    _own(client, tenant, task_id)
    if failure == "changed_image_bytes":
        from postbridge.infrastructure.media_storage import upload_media_object

        with SESSION_LOCAL() as db:
            scene = fiction.profile_for(db.get(AgentTaskOrm, task_id)).scenes[0]
            asset = db.get(MediaAssetOrm, str(scene.media_asset_id))
            upload_media_object(asset.object_key, PNG[:-1] + b"\x00", "image/png")
    if failure == "revoked_actor":
        def revoked(_):
            raise fiction.ValidationError(code="MATERIAL_ACTOR_REVOKED", message="Fixture")
        monkeypatch.setattr(material_selections, "_assert_actor", revoked)

    monkeypatch.setattr(editorial_album_index, "_request", lambda *_: pytest.fail("No index call after failed admission"))
    item_id = _cycle(task_id, tenant, due - timedelta(minutes=2))
    result = tasks.run_agent_task_task.run(task_id, tenant, preparation_id=item_id)
    if failure == "revoked_actor":
        assert result == {}
    else:
        assert result == {"diagnostic": "EDITORIAL_FICTION_IMAGE_REVIEW_REQUIRED"}
    with SESSION_LOCAL() as db:
        for model in (AgentRunOrm, PublicationTargetOrm, MediaGenerationJobOrm):
            assert db.scalar(select(model.id)) is None



@pytest.mark.parametrize("body", [
    "Clock: Contact name@example.test.\nKettle: Understood.",
    "Clock: According to the staff memo the branch closes on Friday.\nKettle: Confirmed.",
    "Clock: I think therefore I am. — Rene Descartes.\nKettle: True.",
    "The library will close on Friday.\nIts reopening is unconfirmed.",
])
def test_obvious_private_or_factual_content_is_held_before_runtime(body):
    with pytest.raises(fiction.ValidationError):
        fiction.from_config({fiction.KEY: {"version": fiction.VERSION, "confirmed": True, "locale": "en",
            "scenes": [{"id": "unsafe", "title": "Closed scene", "body": body}]}})
