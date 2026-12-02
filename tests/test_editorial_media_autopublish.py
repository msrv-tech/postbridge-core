"""Committed media work and explicitly consented single-photo schedule delivery."""

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import hashlib
import json
from threading import Event
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select

from postbridge.db import Base, ENGINE, SESSION_LOCAL, init_db
from postbridge.domain.errors import ExternalApiError, ValidationError
from postbridge.models.domain import (
    AgentTaskOrm, BridgeOrm, ChannelOrm, ContentItemOrm, MediaGenerationJobOrm,
    PublicationPlanOrm, PublicationTargetOrm, TenantOrm,
)
from postbridge.services.ai_image_generation import ImageGenerationResult
from postbridge.services.media_assets import store_media_asset
from postbridge.services.postbridge_workspace_content import _dump_extra, _load_extra
from postbridge.services.video_publication import fingerprint
from postbridge.workers import media_generation_tasks as media, tasks

PNG = base64.b64decode("iVBORw0KGgo=")
HTTPX_CLIENT = httpx.Client


@pytest.fixture
def database(monkeypatch, tmp_path):
    monkeypatch.setenv("MEDIA_STORAGE_TYPE", "local")
    monkeypatch.setenv("MEDIA_STORAGE_PATH", str(tmp_path))
    monkeypatch.setenv("MEDIA_BASE_URL", "https://managed.example.test/core/media")
    Base.metadata.drop_all(bind=ENGINE)
    init_db()


def _job(*, scheduled=False):
    tenant_id, job_id = str(uuid4()), str(uuid4())
    with SESSION_LOCAL() as db:
        db.add(TenantOrm(id=tenant_id, name="Image workspace"))
        db.flush()
        payload = {"prompt": "One frame"}
        if scheduled:
            payload[media.editorial_image_billing.ORIGIN_KEY] = media.editorial_image_billing.ORIGIN
        db.add(MediaGenerationJobOrm(
            id=job_id, tenant_id=tenant_id, target="media", status="pending",
            requester_user_id="editor" if scheduled else None,
            correlation_id="editorial-fixture", request_payload=payload,
        ))
        db.commit()
    return job_id


def _age_job(job_id):
    with SESSION_LOCAL() as db:
        db.get(MediaGenerationJobOrm, job_id).updated_at = datetime.now(UTC) - timedelta(minutes=5)
        db.commit()


def test_recover_missed_and_lost_broker_ack_with_one_worker_generation(database, monkeypatch):
    job_id = _job()
    posts, enqueue_receipts = [], []

    def lost_ack(id, correlation):
        with SESSION_LOCAL() as independent:
            assert independent.get(MediaGenerationJobOrm, id).status == "pending"
        raise RuntimeError("Broker temporarily unavailable")

    monkeypatch.setattr(media.process_media_generation_job_task, "delay", lost_ack)
    assert media.enqueue_media_generation_job(job_id) is False

    def enqueue(id, correlation):
        with SESSION_LOCAL() as independent:
            assert independent.get(MediaGenerationJobOrm, id).status == "pending"
        enqueue_receipts.append((id, correlation))

    monkeypatch.setattr(media.process_media_generation_job_task, "delay", enqueue)
    monkeypatch.setattr(media, "generate_image_bytes", lambda *args, **kw: (
        posts.append(kw["correlation_id"]) or ImageGenerationResult(PNG, "image/png", 7)
    ))
    assert media.dispatch_media_generation_jobs_task.run() == 1
    assert enqueue_receipts == [(job_id, "editorial-fixture")]
    assert media.process_media_generation_job_task.run(job_id) == {"status": "completed"}
    assert media.process_media_generation_job_task.run(job_id) == {"status": "completed"}
    assert media.dispatch_media_generation_jobs_task.run() == 0
    assert posts == ["editorial-fixture"]


def test_competing_media_workers_have_one_paid_attempt(database, monkeypatch):
    job_id = _job()
    started, release = Event(), Event()
    calls = []

    def provider(*args, **kwargs):
        calls.append(job_id)
        started.set()
        assert release.wait(5)
        return ImageGenerationResult(PNG, "image/png", 12)

    monkeypatch.setattr(media, "generate_image_bytes", provider)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(media.process_media_generation_job_task.run, job_id)
        try:
            assert started.wait(5)
            second = workers.submit(media.process_media_generation_job_task.run, job_id)
            assert second.result(timeout=5) == {"status": "running"}
        finally:
            release.set()
        assert first.result(timeout=5) == {"status": "completed"}
    assert calls == [job_id]


def _gitsell_mock(monkeypatch, job_id, handler, *, billing=None):
    calls = []
    monkeypatch.setenv("AI_GATEWAY_BASE_URL", "https://gitsell.tech/api/v1")
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "fixture-key")
    monkeypatch.setenv("AI_IMAGE_GENERATION_MODEL", "fixture-imager")
    if billing is not None:
        monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
        monkeypatch.setenv("SAAS_BASE_URL", "https://saas.example.test")
        monkeypatch.setenv("STATUS_EVENT_WEBHOOK_TOKEN", "test-token")

    def exchange(request):
        if billing is not None and request.url.host == "saas.example.test":
            assert request.method == "POST"
            assert request.url.path == f"/internal/agent/media-generation-jobs/{job_id}"
            assert request.headers["X-Core-Event-Token"] == "test-token"
            return billing(json.loads(request.content))
        calls.append((request.method, request.url.path))
        assert request.url.host == "gitsell.tech"
        assert request.headers["authorization"] == "Bearer fixture-key"
        if request.method == "POST":
            assert request.url.path == "/api/v1/images/generations"
            assert request.headers["X-Correlation-Id"] == job_id
            body = json.loads(request.content)
            assert body["n"] == 1 and body["response_format"] == "b64_json"
            with SESSION_LOCAL() as db:
                job = db.get(MediaGenerationJobOrm, job_id)
                assert job.status == "running" and job.request_payload["_gitsell_image"]
        else:
            assert request.url.path == f"/api/v1/images/generations/by-request/{job_id}"
        return handler(request.method)

    monkeypatch.setattr(httpx, "Client", lambda **kw: HTTPX_CLIENT(transport=httpx.MockTransport(exchange), **kw))
    return calls


def _succeeded(job_id):
    return {"request_key": job_id, "status": "succeeded", "billed_gt": 240,
            "artifact": {"status": "available", "mime_type": "image/png", "size_bytes": len(PNG),
                         "sha256": hashlib.sha256(PNG).hexdigest()},
            "data": [{"b64_json": base64.b64encode(PNG).decode(), "mime_type": "image/png"}]}


def test_gitsell_lost_ack_recovers_by_get_without_another_paid_post(database, monkeypatch):
    job_id = _job()
    responses = iter([
        httpx.Response(200, json={"request_key": job_id, "status": "in_progress", "billed_gt": None}),
        httpx.Response(200, json=_succeeded(job_id)),
    ])

    def handle(method):
        if method == "POST":
            raise httpx.ReadTimeout("Lost paid acknowledgement")
        return next(responses)

    calls = _gitsell_mock(monkeypatch, job_id, handle)
    assert media.process_media_generation_job_task.run(job_id) == {"status": "running"}
    assert media.process_media_generation_job_task.run(job_id) == {"status": "running"}
    _age_job(job_id)
    assert media.reconcile_media_generation_job_task.run(job_id) == {"status": "running"}
    _age_job(job_id)
    assert media.reconcile_media_generation_job_task.run(job_id) == {"status": "completed"}
    assert media.reconcile_media_generation_job_task.run(job_id) == {"status": "skipped"}
    assert [method for method, _ in calls] == ["POST", "GET", "GET"]
    with SESSION_LOCAL() as db:
        job = db.get(MediaGenerationJobOrm, job_id)
        assert job.url and job.media_asset_id and job.usage_tokens_charged == 240


def test_gitsell_definitive_inline_single_rejection_keeps_zero_charge(database, monkeypatch):
    job_id = _job()
    calls = _gitsell_mock(monkeypatch, job_id, lambda _: httpx.Response(400, json={
        "request_key": job_id, "status": "terminal_rejected", "billed_gt": 0,
        "detail": {"code": "IMAGE_REQUEST_INLINE_SINGLE_REQUIRED", "upstream_called": False},
    }))
    assert media.process_media_generation_job_task.run(job_id) == {"status": "failed"}
    assert media.process_media_generation_job_task.run(job_id) == {"status": "failed"}
    with SESSION_LOCAL() as db:
        job = db.get(MediaGenerationJobOrm, job_id)
        assert job.usage_tokens_charged == 0
        assert job.error_payload["details"]["provider_code"] == "IMAGE_REQUEST_INLINE_SINGLE_REQUIRED"
    assert [method for method, _ in calls] == ["POST"]


def test_gitsell_missing_status_is_not_permission_to_repeat(database, monkeypatch):
    job_id = _job()
    def handle(method):
        if method == "POST":
            raise httpx.ReadTimeout("Lost paid acknowledgement")
        return httpx.Response(404, json={"detail": {"code": "IMAGE_REQUEST_NOT_FOUND"}})
    calls = _gitsell_mock(monkeypatch, job_id, handle)
    assert media.process_media_generation_job_task.run(job_id) == {"status": "running"}
    _age_job(job_id)
    assert media.reconcile_media_generation_job_task.run(job_id) == {"status": "running"}
    assert media.process_media_generation_job_task.run(job_id) == {"status": "running"}
    assert [method for method, _ in calls] == ["POST", "GET"]
    with SESSION_LOCAL() as db:
        assert db.get(MediaGenerationJobOrm, job_id).usage_tokens_charged is None


@pytest.mark.parametrize(("http_status", "error_code"), [
    (402, "MEDIA_GENERATION_BUDGET_DENIED"),
    (403, "MEDIA_GENERATION_BUDGET_DENIED"),
    (503, "MEDIA_GENERATION_BUDGET_UNAVAILABLE"),
    (200, "MEDIA_GENERATION_BUDGET_UNAVAILABLE"),
])
def test_hosted_scheduled_image_fails_closed_before_provider(database, monkeypatch, http_status, error_code):
    job_id = _job(scheduled=True)

    def billing(payload):
        assert payload["action"] == "authorize"
        return httpx.Response(http_status, json={"job_id": "wrong-id", "authorized": True})

    provider = _gitsell_mock(monkeypatch, job_id, lambda *_: pytest.fail("No paid generation"), billing=billing)
    assert media.process_media_generation_job_task.run(job_id) == {"status": "failed"}
    assert media.process_media_generation_job_task.run(job_id) == {"status": "failed"}
    assert media.settle_editorial_image_billing_task.run(job_id) is False
    with SESSION_LOCAL() as db:
        job = db.get(MediaGenerationJobOrm, job_id)
        assert job.error_code == error_code and job.usage_tokens_charged is None
    assert provider == []


def test_hosted_image_callback_survives_lost_broker_and_ack(database, monkeypatch):
    job_id = _job(scheduled=True)
    billed = {}
    billing_actions = []
    sent, release = Event(), Event()

    def billing(payload):
        action = payload["action"]
        billing_actions.append(action)
        with SESSION_LOCAL() as db:
            job = db.get(MediaGenerationJobOrm, job_id)
            assert payload == {"tenant_id": job.tenant_id, "action": action}
            if action == "authorize":
                assert job.status == "running" and job.requester_user_id == "editor"
                assert not job.request_payload.get(media._BILLING_AUTHORIZED)
                return httpx.Response(200, json={"job_id": job_id, "authorized": True})
            assert job.status == "completed" and job.usage_tokens_charged == 240
        key = f"core-media-generation-job:{job_id}"
        if key not in billed:
            billed[key] = 240
            raise httpx.ReadTimeout("Lost accounting acknowledgement")
        return httpx.Response(200, json={
            "job_id": job_id, "status": "completed", "usage_tokens_charged": 240, "idempotency_key": key,
        })

    def provider(method):
        if method == "POST":
            with SESSION_LOCAL() as db:
                assert db.get(MediaGenerationJobOrm, job_id).request_payload[media._BILLING_AUTHORIZED] is True
            sent.set()
            assert release.wait(5)
            raise httpx.ReadTimeout("Lost generation acknowledgement")
        return httpx.Response(200, json=_succeeded(job_id))

    calls = _gitsell_mock(monkeypatch, job_id, provider, billing=billing)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(media.process_media_generation_job_task.run, job_id)
        assert sent.wait(5)
        second = workers.submit(media.process_media_generation_job_task.run, job_id)
        assert second.result(timeout=5) == {"status": "running"}
        release.set()
        assert first.result(timeout=5) == {"status": "running"}
    assert billing_actions == ["authorize"]
    assert media.settle_editorial_image_billing_task.run(job_id) is False
    _age_job(job_id)
    assert media.reconcile_media_generation_job_task.run(job_id) == {"status": "completed"}

    def lost_broker(*_):
        raise RuntimeError("Broker unavailable")

    monkeypatch.setattr(media.settle_editorial_image_billing_task, "delay", lost_broker)
    assert media.dispatch_media_generation_jobs_task.run() == 0
    monkeypatch.setattr(media.settle_editorial_image_billing_task, "delay", media.settle_editorial_image_billing_task.run)
    assert media.dispatch_media_generation_jobs_task.run() == 1
    assert media.dispatch_media_generation_jobs_task.run() == 1
    assert media.dispatch_media_generation_jobs_task.run() == 0
    assert media.process_media_generation_job_task.run(job_id) == {"status": "completed"}
    assert billing_actions == ["authorize", "account", "account"]
    assert [method for method, _ in calls] == ["POST", "GET"]
    assert list(billed.values()) == [240]


def _editorial(platform, *, confirmed=True, with_image=True, active=True, mode="guarded_auto_publish",
               adaptation="rule_only"):
    tenant, source, target, bridge, post, task = (str(uuid4()) for _ in range(6))
    due = (datetime.now(UTC) - timedelta(minutes=2)).replace(microsecond=0)
    slug = "@selected_image" if platform == "telegram" else "-1133"
    settings = {"adaptation": {"mode": adaptation}, "fixture_format": platform}
    consent = {"confirmed": confirmed, "bridge_id": bridge, "target_channel_id": target,
               "target_external_id": slug, "settings_hash": fingerprint(settings)}
    with SESSION_LOCAL() as db:
        db.add(TenantOrm(id=tenant, name=f"Workspace {platform}"))
        db.flush()
        db.add_all([
            ChannelOrm(id=source, tenant_id=tenant, platform="postbridge", kind="source",
                       title="Workspace drafts", external_id=f"pb/{tenant}", status="connected"),
            ChannelOrm(id=target, tenant_id=tenant, platform=platform, kind="destination",
                       title="Only chosen target", external_id=slug, status="connected"),
        ])
        db.flush()
        db.add(BridgeOrm(id=bridge, tenant_id=tenant, saas_user_id="owner", source_channel_id=source,
                         target_channel_id=target, mode="live_sync", status="active" if active else "paused",
                         settings_json=settings))
        url = store_media_asset(db, tenant_id=tenant, data=PNG, content_type="image/png", commit=False)["url"] if with_image else None
        title, text = ("A finished article", "Ready text") if platform == "telegram" else (
            "A record for a second workspace", "Our trial garden opened this week."
        )
        db.add(ContentItemOrm(id=post, tenant_id=tenant, source_type="postbridge", title=title,
                             body_markdown=text, status="draft", media_url=url, media_urls=[url] if url else None,
                             body_structured_json=_dump_extra({"link_url": "https://article.example.test"})))
        db.flush()
        db.add(AgentTaskOrm(id=task, tenant_id=tenant, channel_id=source, mode="post_copilot", status="active",
                           goal_text="Deliver a ready image", autonomy_mode=mode, created_by="owner",
                           content_item_id=post, schedule_cron="*/5 * * * *", timezone="UTC", next_run_at=due,
                           task_config_json=json.dumps({"editorial_media": consent})))
        db.commit()
    return tenant, task, due.isoformat(), post, target, slug


@pytest.mark.parametrize("platform", ["telegram", "max"])
def test_ready_editorial_draft_is_one_scheduled_target_even_under_race(database, monkeypatch, platform):
    tenant, task_id, due, content_id, channel_id, slug = _editorial(platform)
    dispatched = []
    monkeypatch.setattr(tasks.run_agent_task_task, "delay", lambda *args: dispatched.append(args))
    assert tasks.process_due_agent_tasks_task.run() == 1
    assert dispatched == [(task_id, tenant, due)]
    with ThreadPoolExecutor(max_workers=2) as workers:
        runs = [workers.submit(tasks.run_agent_task_task.run, *dispatched[0]) for _ in range(2)]
        results = [run.result(timeout=7) for run in runs]
    accepted, = [result for result in results if result]
    target_id = accepted["publication_target_id"]
    assert tasks.run_agent_task_task.run(task_id, tenant, due) == {}
    with SESSION_LOCAL() as db:
        assert db.scalar(select(func.count()).select_from(PublicationPlanOrm)) == 1
        assert db.scalar(select(func.count()).select_from(PublicationTargetOrm)) == 1
        assert db.get(PublicationTargetOrm, target_id).channel_id == channel_id
        assert db.get(ContentItemOrm, content_id).status == "draft"

    sent = []
    class Publisher:
        def publish_post(self, target, payload, credentials=None):
            sent.append((target, payload))
            return "provider-123"

    monkeypatch.setattr("postbridge.services.publication_target_executor.get_publisher", lambda _: Publisher())
    receipts = []
    monkeypatch.setattr(tasks.process_publication_target_task, "delay", lambda *args: receipts.append(args))
    tasks.process_due_agent_tasks_task.run()
    assert receipts == [(target_id, f"editorial-media:{target_id}")]
    assert tasks.process_publication_target_task.run(*receipts[0]) == 1
    assert tasks.process_publication_target_task.run(*receipts[0]) == 0
    assert len(sent) == 1 and sent[0][0] == slug and len(sent[0][1].article_media) == 1
    assert sent[0][1].link_url == "https://article.example.test"
    with SESSION_LOCAL() as db:
        assert db.get(ContentItemOrm, content_id).status == "published"
        assert db.get(PublicationTargetOrm, target_id).external_post_id == "provider-123"


@pytest.mark.parametrize(("options", "diagnostic"), [
    ({"confirmed": False}, "EDITORIAL_MEDIA_CONSENT_REQUIRED"),
    ({"mode": "full_manual"}, "EDITORIAL_MEDIA_CONSENT_REQUIRED"),
    ({"active": False}, "EDITORIAL_MEDIA_BRIDGE_CHANGED"),
    ({"with_image": False}, "EDITORIAL_MEDIA_IMAGE_REQUIRED"),
    ({"adaptation": "ai_auto"}, "EDITORIAL_MEDIA_REVIEW_REQUIRED"),
])
def test_unready_editorial_schedule_keeps_usable_draft(database, monkeypatch, options, diagnostic):
    tenant, task, due, content_id, _, _ = _editorial("telegram", **options)
    monkeypatch.setattr("postbridge.services.bridge_adaptation._default_generator",
                        lambda **_: pytest.fail("Ready-draft delivery cannot start a paid adaptation"))
    result = tasks.run_agent_task_task.run(task, tenant, due)
    assert result == {"content_item_id": content_id, "status": "draft", "diagnostic": diagnostic}
    with SESSION_LOCAL() as db:
        content = db.get(ContentItemOrm, content_id)
        assert content.status == "draft" and content.body_markdown == "Ready text"
        assert _load_extra(content.body_structured_json)["editorial_media_diagnostic"] == diagnostic
        assert db.scalar(select(func.count()).select_from(PublicationTargetOrm)) == 0


def test_editorial_schedule_cannot_use_another_workspace_bridge(database):
    tenant, task, due, content_id, _, _ = _editorial("telegram")
    _, other_task, _, _, _, _ = _editorial("max")
    with SESSION_LOCAL() as db:
        row = db.get(AgentTaskOrm, task)
        row.task_config_json = db.get(AgentTaskOrm, other_task).task_config_json
        db.commit()
    result = tasks.run_agent_task_task.run(task, tenant, due)
    assert result == {"content_item_id": content_id, "status": "draft", "diagnostic": "EDITORIAL_MEDIA_BRIDGE_CHANGED"}
    with SESSION_LOCAL() as db:
        assert db.scalar(select(func.count()).select_from(PublicationTargetOrm)) == 0


def test_changed_editorial_consent_stops_pending_dispatch(database, monkeypatch):
    tenant, task, due, content_id, _, _ = _editorial("max")
    target_id = tasks.run_agent_task_task.run(task, tenant, due)["publication_target_id"]
    with SESSION_LOCAL() as db:
        db.get(AgentTaskOrm, task).status = "paused"
        db.commit()
    monkeypatch.setattr("postbridge.services.publication_target_executor.get_publisher",
                        lambda _: pytest.fail("No publication without current consent"))
    with pytest.raises(ValidationError) as error:
        tasks.process_publication_target_task.run(target_id)
    assert error.value.code == "EDITORIAL_MEDIA_CONSENT_REQUIRED"
    with SESSION_LOCAL() as db:
        assert db.get(ContentItemOrm, content_id).status == "draft"
        assert db.get(PublicationTargetOrm, target_id).status == "failed"


def test_hosted_delivery_rechecks_the_current_workspace_actor(database, monkeypatch):
    tenant, task, due, content_id, _, _ = _editorial("telegram")
    target_id = tasks.run_agent_task_task.run(task, tenant, due)["publication_target_id"]
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    monkeypatch.setenv("SAAS_BASE_URL", "https://saas.example.test")
    monkeypatch.setenv("STATUS_EVENT_WEBHOOK_TOKEN", "test-token")

    def authorize(request):
        assert request.method == "POST"
        assert request.url.path == "/internal/agent/authorize-material-run"
        assert request.headers["X-Core-Event-Token"] == "test-token"
        assert json.loads(request.content) == {"tenant_id": tenant, "actor_id": "owner"}
        return httpx.Response(403)

    monkeypatch.setattr(httpx, "Client", lambda **kw: HTTPX_CLIENT(transport=httpx.MockTransport(authorize), **kw))
    monkeypatch.setattr("postbridge.services.publication_target_executor.get_publisher",
                        lambda _: pytest.fail("No publication after a workspace permission refusal"))
    with pytest.raises(ValidationError) as error:
        tasks.process_publication_target_task.run(target_id)
    assert error.value.code == "EDITORIAL_MEDIA_CONSENT_REQUIRED"
    with SESSION_LOCAL() as db:
        assert db.get(ContentItemOrm, content_id).status == "draft"


def test_another_schedule_occurrence_does_not_repeat_an_unknown_delivery(database, monkeypatch):
    tenant, task, due, content_id, _, _ = _editorial("max")
    target_id = tasks.run_agent_task_task.run(task, tenant, due)["publication_target_id"]
    sends = []

    class Publisher:
        def publish_post(self, target, payload, credentials=None):
            sends.append(target)
            raise ExternalApiError(
                code="ACK_UNKNOWN", message="Unknown delivery acknowledgement", source="max", retryable=True
            )

    monkeypatch.setattr("postbridge.services.publication_target_executor.get_publisher", lambda _: Publisher())
    with pytest.raises(ExternalApiError):
        tasks.process_publication_target_task.run(target_id)
    assert tasks.process_publication_target_task.run(target_id) == 0
    with SESSION_LOCAL() as db:
        next_due = datetime.now(UTC) - timedelta(seconds=1)
        db.get(AgentTaskOrm, task).next_run_at = next_due
        db.commit()
        assert db.get(ContentItemOrm, content_id).status == "draft"
    replay = tasks.run_agent_task_task.run(task, tenant, next_due.isoformat())
    assert replay == {"content_item_id": content_id, "publication_target_id": target_id, "status": "unknown"}
    assert sends == ["-1133"]
