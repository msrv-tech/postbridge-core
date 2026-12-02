import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from threading import Event
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from postbridge.db import Base, ENGINE, init_db
from postbridge.models.domain import MediaAssetOrm, TenantOrm, VideoProductionJobOrm
from postbridge.services.video_studio import cancel_project, create_project, get_project
from postbridge.workers import video_tasks
from tests.test_video_autopilot import mock_gateway, request as video_request
from tests.test_video_studio import PNG

CLIENT = httpx.Client
IMAGE_POST = "/api/v1/bounded/images/generations"


@pytest.fixture
def keyed(monkeypatch, tmp_path):
    for key, value in {
        "VIDEO_STUDIO_ENABLED": "1", "VIDEO_AI_ENABLED": "1", "POSTBRIDGE_APP_MODE": "selfhost",
        "VIDEO_AI_SELFHOST_BUDGET_UNITS": "1000", "AI_GATEWAY_BASE_URL": "https://gitsell.ru/api/v1",
        "AI_GATEWAY_API_KEY": "fixture-proxy-token", "AI_GATEWAY_DEFAULT_MODEL": "storyboard-model",
        "MEDIA_STORAGE_TYPE": "local", "MEDIA_STORAGE_PATH": str(tmp_path / "storage"),
        "MEDIA_BASE_URL": "https://media.example.test/media",
    }.items():
        monkeypatch.setenv(key, value)
    Base.metadata.drop_all(bind=ENGINE)
    init_db()
    factory = sessionmaker(ENGINE, expire_on_commit=False)
    monkeypatch.setattr(video_tasks, "SESSION_LOCAL", factory)
    tenant = str(uuid4())
    with factory() as db:
        db.add(TenantOrm(id=tenant, name="Synthetic video workspace"))
        db.commit()
        yield db, tenant, tmp_path


def _past_lease(db, job_id):
    db.expire_all()
    db.get(VideoProductionJobOrm, job_id).lease_until = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()


def _install_transport(monkeypatch, handler):
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: CLIENT(transport=httpx.MockTransport(handler), **kwargs))


def _provider_id(key):
    return sha256(key.encode()).hexdigest()[:32]


def _success(key, *, valid_hash=True):
    return {
        "id": _provider_id(key), "request_key": key, "status": "succeeded", "billed_gt": 20,
        "usage": {"total_tokens": 987},  # The definitive bill is billed_gt.
        "artifact": {"status": "available", "mime_type": "image/png", "size_bytes": len(PNG),
                     "sha256": sha256(PNG if valid_hash else b"wrong artifact").hexdigest()},
        "data": [{"b64_json": base64.b64encode(PNG).decode("ascii"), "mime_type": "image/png"}],
    }


def test_readback_resumes_once_with_exact_usage_and_asset(keyed, monkeypatch):
    db, tenant, tmp_path = keyed
    for name, value in {"POSTBRIDGE_APP_MODE": "saas", "SAAS_BASE_URL": "https://saas.example.test",
                        "STATUS_EVENT_WEBHOOK_TOKEN": "fixture-event-token"}.items():
        monkeypatch.setenv(name, value)
    payload = video_request().model_copy(update={"billing_reservation_id": str(uuid4()), "billing_budget_units": 1000})
    project = create_project(db, tenant, payload)
    job_id = project["current"]["job_id"]
    key = f"video:{job_id}:image:0"
    text_calls = mock_gateway(monkeypatch)
    provider_calls, budgets = [], []
    posting, post_release, reading, read_release = Event(), Event(), Event(), Event()
    get_results = iter([
        {"id": _provider_id(key), "request_key": key, "status": "in_progress", "billed_gt": None},
        _success(key, valid_hash=False),
        _success(key),
    ])

    def transport(request):
        body = json.loads(request.content) if request.method == "POST" else {}
        if request.url.host == "saas.example.test":
            assert request.url.path == "/internal/video/authorize"
            assert body["reservation_id"] == payload.billing_reservation_id
            budgets.append(body["spent_units"])
            return httpx.Response(200, json={"authorized": True})
        assert request.url.host == "gitsell.ru"
        assert request.headers["authorization"] == "Bearer fixture-proxy-token"
        if request.method == "POST":
            sent_key = request.headers["X-Correlation-Id"]
            provider_calls.append(("POST", sent_key))
            assert request.url.path == IMAGE_POST
            assert body["model"] == "gemini-2.5-flash-image" and body["response_format"] == "b64_json" and body["n"] == 1
            with video_tasks.SESSION_LOCAL() as check:
                progress = check.get(VideoProductionJobOrm, job_id).progress_json
                step = progress["steps"][sent_key.split(":", 2)[2]]
                assert step["state"] == "started" and step["correlation_id"] == sent_key
                assert progress["image_settlement_pending"]
            if sent_key == key:
                assert body["max_units"] == 990
                posting.set()
                assert post_release.wait(10)
                raise httpx.ReadTimeout("Lost paid acknowledgement")
            assert body["max_units"] == 970
            return httpx.Response(200, json=_success(sent_key))
        provider_calls.append(("GET", key))
        assert request.url.path == f"/api/v1/images/generations/by-request/{key}"
        result = next(get_results)
        if result == _success(key):
            reading.set()
            assert read_release.wait(10)
        return httpx.Response(200, json=result)

    _install_transport(monkeypatch, transport)
    with ThreadPoolExecutor(max_workers=2) as workers:
        submitted = workers.submit(video_tasks.process_video_job.run, job_id)
        try:
            assert posting.wait(10)
            workers.submit(video_tasks.process_video_job.run, job_id).result(timeout=10)
        finally:
            post_release.set()
        submitted.result(timeout=10)
        assert provider_calls == [("POST", key)]
        for expected_status, expected_units in (("in_progress", None), ("artifact_unverified", 20)):
            _past_lease(db, job_id)
            video_tasks.process_video_job.run(job_id)
            db.expire_all()
            waiting = get_project(db, tenant, project["id"])["current"]
            operation, = waiting["image_operations"]
            assert waiting["status"] == "queued" and waiting["usage"]["uncertain"]
            assert operation["status"] == expected_status and operation["billed_gt"] == expected_units
            assert operation["asset_id"] is None
        _past_lease(db, job_id)
        resumed = workers.submit(video_tasks.process_video_job.run, job_id)
        try:
            assert reading.wait(10)
            workers.submit(video_tasks.process_video_job.run, job_id).result(timeout=10)
        finally:
            read_release.set()
        resumed.result(timeout=45)

    db.expire_all()
    current = get_project(db, tenant, project["id"])["current"]
    assert current["status"] == "succeeded" and current["usage"]["tokens_charged"] == 50
    assert not current["usage"]["uncertain"]
    first, second = current["image_operations"]
    assert first["artifact"] == {
        "sha256": sha256(PNG).hexdigest(), "mime_type": "image/png", "size_bytes": len(PNG),
    }
    assert first["provider_request_id"] == _provider_id(key) and first["status"] == "succeeded"
    assert first["asset_id"] == current["scenes"][0]["asset_id"]
    assert second["asset_id"] == current["scenes"][1]["asset_id"] != first["asset_id"]
    asset = db.get(MediaAssetOrm, first["asset_id"])
    assert asset.tenant_id == tenant and (tmp_path / "storage" / asset.object_key).read_bytes() == PNG
    assert not db.get(VideoProductionJobOrm, job_id).progress_json["image_settlement_pending"]
    assert provider_calls == [("POST", key), ("GET", key), ("GET", key), ("GET", key),
                              ("POST", f"video:{job_id}:image:1")]
    assert budgets == [0, 10, 30] and len(text_calls) == 1
    video_tasks.process_video_job.run(job_id)
    video_tasks.settle_video_scenes.run(job_id)
    assert len(provider_calls) == 5


@pytest.mark.parametrize(
    ("outcome", "expected_status", "units", "uncertain", "expected_error"),
    [
        ("rejected", "terminal_rejected", 0, False, "VIDEO_IMAGE_GENERATION_REJECTED"),
        ("expired", "artifact_expired", 20, False, "VIDEO_IMAGE_ARTIFACT_EXPIRED"),
        ("404", "not_found", None, True, "VIDEO_AI_RECONCILIATION_REQUIRED"),
        ("401", "unauthorized", None, True, "VIDEO_AI_RECONCILIATION_REQUIRED"),
        ("moved", "instance_changed", None, True, "VIDEO_AI_RECONCILIATION_REQUIRED"),
    ],
)
def test_readback_terminal_or_ambiguous_never_regenerates(
    keyed, monkeypatch, outcome, expected_status, units, uncertain, expected_error,
):
    db, tenant, _ = keyed
    project = create_project(db, tenant, video_request())
    job_id = project["current"]["job_id"]
    key = f"video:{job_id}:image:0"
    mock_gateway(monkeypatch)
    calls = []

    def transport(request):
        calls.append((request.method, request.url.host))
        if request.method == "POST":
            assert request.headers["X-Correlation-Id"] == key
            # A POST acknowledgement may itself report that the same operation is pending.
            return httpx.Response(202, json={"request_key": key, "status": "in_progress", "billed_gt": None})
        assert request.url.path == f"/api/v1/images/generations/by-request/{key}"
        if outcome == "rejected":
            return httpx.Response(200, json={"request_key": key, "status": "terminal_rejected", "billed_gt": 0,
                                             "detail": {"code": "IMAGE_OPERATION_INTERRUPTED"}})
        if outcome == "expired":
            return httpx.Response(410, json={"request_key": key, "status": "succeeded", "billed_gt": 20,
                                             "artifact": {"status": "expired"}})
        if outcome == "401":
            return httpx.Response(401, text="Access denied")
        return httpx.Response(int(outcome), json={"detail": {"code": "fixture"}})

    _install_transport(monkeypatch, transport)
    video_tasks.process_video_job.run(job_id)
    if outcome == "moved":
        monkeypatch.setenv("AI_GATEWAY_BASE_URL", "https://gitsell.tech/api/v1")
    _past_lease(db, job_id)
    video_tasks.process_video_job.run(job_id)
    db.expire_all()
    current = get_project(db, tenant, project["id"])["current"]
    operation, = current["image_operations"]
    assert current["status"] == "failed" and current["error_code"] == expected_error
    assert operation["status"] == expected_status and operation["billed_gt"] == units and operation["asset_id"] is None
    assert current["usage"]["tokens_charged"] == 10 + (units or 0) and current["usage"]["uncertain"] is uncertain
    video_tasks.process_video_job.run(job_id)
    assert calls == ([("POST", "gitsell.ru")] if outcome == "moved" else [("POST", "gitsell.ru"), ("GET", "gitsell.ru")])


def test_cancelled_video_financial_readback_has_no_new_render_or_generation(keyed, monkeypatch):
    db, tenant, _ = keyed
    project = create_project(db, tenant, video_request())
    job_id = project["current"]["job_id"]
    key = f"video:{job_id}:image:0"
    mock_gateway(monkeypatch)
    provider_calls, dispatch = [], []

    def transport(request):
        provider_calls.append(request.method)
        if request.method == "POST":
            raise KeyboardInterrupt("Worker died after sending the image request")
        assert request.url.path == f"/api/v1/images/generations/by-request/{key}"
        return httpx.Response(200, json=_success(key))

    _install_transport(monkeypatch, transport)
    with pytest.raises(KeyboardInterrupt):
        video_tasks.process_video_job.run(job_id)
    cancel_project(db, tenant, project["id"], 1)
    _past_lease(db, job_id)
    monkeypatch.setenv("VIDEO_STUDIO_ENABLED", "0")
    monkeypatch.setattr(video_tasks.celery_app, "send_task", lambda name, *, args, queue: dispatch.append((name, args, queue)))
    video_tasks.dispatch_video_jobs.run()
    assert dispatch == [("postbridge.video.settle_scenes", [job_id], "video")]
    video_tasks.settle_video_scenes.run(job_id)
    _past_lease(db, job_id)
    video_tasks.settle_video_scenes.run(job_id)
    db.expire_all()
    result = get_project(db, tenant, project["id"])["current"]
    operation, = result["image_operations"]
    assert result["status"] == "cancelled" and result["output_asset_id"] is None
    assert result["usage"]["tokens_charged"] == 30 and not result["usage"]["uncertain"]
    assert operation["asset_id"] and operation["asset_id"] == result["scenes"][0]["asset_id"]
    assert list(db.scalars(select(MediaAssetOrm.id))) == [operation["asset_id"]]
    assert provider_calls == ["POST", "GET"]


def test_preexisting_unknown_attempt_never_adopts_new_gateway_identity(keyed, monkeypatch):
    db, tenant, _ = keyed
    monkeypatch.setenv("AI_GATEWAY_BASE_URL", "https://legacy.example.test")
    mock_gateway(monkeypatch, fail_image=True)
    project = create_project(db, tenant, video_request())
    job_id = project["current"]["job_id"]
    video_tasks.process_video_job.run(job_id)
    _past_lease(db, job_id)
    job = db.get(VideoProductionJobOrm, job_id)
    job.status = "queued"  # Exercise a legacy worker recovery without changing historical production data.
    db.commit()
    monkeypatch.setenv("AI_GATEWAY_BASE_URL", "https://gitsell.ru/api/v1")
    _install_transport(monkeypatch, lambda _: pytest.fail("No new generation or lookup without an instance binding"))
    video_tasks.process_video_job.run(job_id)
    db.expire_all()
    current = get_project(db, tenant, project["id"])["current"]
    assert "image_operations" not in current and current["error_code"] == "VIDEO_AI_RECONCILIATION_REQUIRED"
    assert current["usage"]["tokens_charged"] == 10 and current["usage"]["uncertain"]
