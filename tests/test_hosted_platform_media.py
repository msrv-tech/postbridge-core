"""Hosted platform policy and exact in-flight recovery without provider access."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from postbridge.db import SESSION_LOCAL
from postbridge.domain.errors import ValidationError
from postbridge.integrations.gitsell import openai_media
from postbridge.models.domain import MediaGenerationJobOrm, VideoAgentExecutionOrm, VideoProductionJobOrm
from postbridge.services import editorial_image_billing, hosted_image_generation, video_generation_mode, video_studio
from postbridge.services.ai_image_generation import ImageGenerationResult
from postbridge.services.video_openai_media import require_hosted_scope
from postbridge.services.video_schedules import enqueue_video_agent_run
from postbridge.workers import media_generation_tasks as media
from tests.test_editorial_media_autopublish import PNG, _age_job, _job, database
from tests.test_video_schedules import create, scheduled
from tests.test_video_studio import error, request, state


@pytest.fixture
def hosted(monkeypatch):
    for key, value in {
        "POSTBRIDGE_APP_MODE": "saas", "VIDEO_STUDIO_ENABLED": "1", "VIDEO_AI_ENABLED": "1",
        "VIDEO_OPENAI_MEDIA_ENABLED": "1", "VIDEO_SPEECH_ENABLED": "1",
        "AI_GATEWAY_BASE_URL": "https://gitsell.tech/api/v1", "AI_GATEWAY_API_KEY": "fixture",
        "AI_GATEWAY_DEFAULT_MODEL": "fixture-text", "SAAS_BASE_URL": "https://hosted.example",
        "STATUS_EVENT_WEBHOOK_TOKEN": "fixture-internal",
    }.items():
        monkeypatch.setenv(key, value)


def test_new_scheduled_workspace_enrolls_and_pins_exact_platform_receipt(scheduled, hosted, monkeypatch):
    db, tenant, *_ = scheduled
    plain = create(scheduled)
    generated = create(scheduled, auto=True)
    db.commit()
    montage = enqueue_video_agent_run(db, tenant_id=tenant, task_id=plain.id, occurrence_key="new-montage")
    run = enqueue_video_agent_run(db, tenant_id=tenant, task_id=generated.id, occurrence_key="new-generated")
    db.commit()
    record = db.get(VideoAgentExecutionOrm, run.id)
    assert record.input_snapshot["platform_generation_policy"] == 1
    assert "platform_generation_policy" not in db.get(VideoAgentExecutionOrm, montage.id).input_snapshot
    assert "generation_profile" not in record.input_snapshot["video"]
    record.lease_token = "worker"
    record.lease_until = datetime.now(UTC) + timedelta(minutes=3)
    db.commit()
    client = httpx.Client
    calls = []

    def resolve(req):
        calls.append(req.url.path)
        assert req.headers["x-core-event-token"] == "fixture-internal"
        return httpx.Response(200, json={"managed": True, "mode": "openai", "revision": 0})

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(resolve), **kwargs))
    monkeypatch.setattr(openai_media, "available_profiles", lambda _: {"image": openai_media.IMAGE_MODEL})
    video_generation_mode.pin_run_mode(db, record, "worker")
    assert video_generation_mode.resolved_video_input(record.input_snapshot)["generation_profile"] == {
        "image": {"provider": "openai", "model": openai_media.IMAGE_MODEL},
    }
    assert calls == ["/internal/video/generation-mode/resolve"]


def test_manual_enforces_server_mode_and_replays_original_after_admin_switch(state, hosted):
    db, tenant, other, material, _ = state
    manual = request(material, language="en", narration_enabled=True, billing_budget_units=8300,
        billing_reservation_id=str(uuid4()), generation_profile={
            "speech": {"provider": "google", "model": "unavailable-user-model", "voices_by_language": {"en": "Puck"}},
        })
    with error("VIDEO_GENERATION_PROFILE_UNAVAILABLE"):
        video_studio.create_project(db, tenant, manual, platform_mode={})
    db.rollback()
    original = video_studio.create_project(db, tenant, manual, platform_mode={"mode": "openai", "revision": 0})
    rev = original["current"]["id"]
    job = db.get(VideoProductionJobOrm, original["current"]["job_id"])
    selection = job.progress_json["platform_media_generation"]
    assert selection == {"mode": "openai", "revision": 0, "generation_profile": {
        "speech": {"provider": "openai", "model": openai_media.SPEECH_MODEL,
                   "voices_by_language": {"en": "marin"}},
    }}
    assert original["current"]["generation_profile"] == selection["generation_profile"]
    assert job.progress_json["billing"]["limit_units"] == 8300
    require_hosted_scope(db, tenant, rev, video_studio.get_settings())
    with error("VIDEO_POST_NOT_FOUND"):
        require_hosted_scope(db, other, rev, video_studio.get_settings())
    assert video_studio.create_project(db, tenant, manual, platform_mode={"mode": "gemini", "revision": 1})["id"] == original["id"]
    assert db.get(VideoProductionJobOrm, job.id).progress_json["platform_media_generation"] == selection
    update = manual.model_copy(update={"request_key": str(uuid4()), "billing_reservation_id": str(uuid4())})
    result = video_studio.create_project(db, tenant, update, platform_mode={"mode": "gemini", "revision": 1})
    fresh = db.get(VideoProductionJobOrm, result["current"]["job_id"])
    assert fresh.progress_json["platform_media_generation"]["generation_profile"]["speech"] == {
        "provider": "google", "model": "gemini-2.5-flash-tts", "voices_by_language": {"en": "Kore"},
    }


def test_mixed_moving_video_keeps_its_visual_route_and_pins_speech(hosted):
    video = video_studio.VideoCreate(brief="Moving clip with narration", request_key="moving-demo", mode="autopilot",
        language="ru", narration_enabled=True, generated_visuals="video")
    bound = video_generation_mode.bind_manual_video(video, {"mode": "openai", "revision": 4})
    assert bound["generation_profile"] == {"speech": {"provider": "openai", "model": openai_media.SPEECH_MODEL,
                                                    "voices_by_language": {"ru": "cedar"}}}


@pytest.mark.parametrize("scheduled_image", [True, False])
def test_hosted_image_readback_keeps_mode_and_bills_once(database, hosted, monkeypatch, scheduled_image):
    job_id = _job(scheduled=scheduled_image)
    with SESSION_LOCAL() as db:
        row = db.get(MediaGenerationJobOrm, job_id)
        row.requester_user_id = "editor"
        row.request_payload = {**row.request_payload, editorial_image_billing.PLATFORM_IMAGE_POLICY: 1,
                               "model": "user-override"}
        db.commit()
    attempts, admissions, bills = [], [], {}

    def authorize(tenant, key, actor):
        admissions.append((key, actor))
        return {"authorized": True, "generation_mode": {"mode": "openai", "revision": 0}}

    def exchange(key, decision, base, *, body=None, known_units=None, operation_id=None):
        assert key == job_id and decision["mode"] == "openai" and decision["max_units"] == 256000
        with SESSION_LOCAL() as independent:
            assert independent.get(MediaGenerationJobOrm, key).request_payload[hosted_image_generation.DECISION_KEY] == decision
        if body is not None:
            attempts.append(("POST", body["model"]))
            raise ValidationError(code=media.UNKNOWN, message="Lost ACK")
        attempts.append(("GET", decision["request_body_sha256"]))
        return ImageGenerationResult(PNG, "image/png", 125, audit={"provider_billed_usd": "0.001"})

    def account(row):
        bills.setdefault(row.id, row.usage_tokens_charged)
        return True

    monkeypatch.setattr(editorial_image_billing, "authorize", authorize)
    monkeypatch.setattr(editorial_image_billing, "settle", account)
    monkeypatch.setattr(openai_media, "image_upper_bound", lambda _: 256000)
    monkeypatch.setattr(hosted_image_generation, "exchange", exchange)
    assert media.process_media_generation_job_task.run(job_id) == {"status": "running"}
    assert media.process_media_generation_job_task.run(job_id) == {"status": "running"}
    _age_job(job_id)
    assert media.reconcile_media_generation_job_task.run(job_id) == {"status": "completed"}
    assert media.settle_editorial_image_billing_task.run(job_id)
    assert not media.settle_editorial_image_billing_task.run(job_id)
    assert admissions == [(job_id, "editor")]
    assert len(attempts) == 2 and attempts[0] == ("POST", openai_media.IMAGE_MODEL) and attempts[1][0] == "GET"
    assert bills == {job_id: 125}


def test_missing_image_ceiling_fails_before_paid_call(database, hosted, monkeypatch):
    job_id = _job(scheduled=True)
    with SESSION_LOCAL() as db:
        job = db.get(MediaGenerationJobOrm, job_id)
        job.request_payload = {**job.request_payload, editorial_image_billing.PLATFORM_IMAGE_POLICY: 1}
        db.commit()
    monkeypatch.setattr(editorial_image_billing, "authorize", lambda *_: {"generation_mode": {"mode": "openai", "revision": 0}})
    monkeypatch.setattr(openai_media, "_capability_profiles", lambda _: {"image": {"available": True, "model": openai_media.IMAGE_MODEL}})
    monkeypatch.setattr(hosted_image_generation, "exchange", lambda *_a, **_kw: pytest.fail("A paid call would be attempted"))
    assert media.process_media_generation_job_task.run(job_id) == {"status": "failed"}
    with SESSION_LOCAL() as db:
        job = db.scalar(select(MediaGenerationJobOrm).where(MediaGenerationJobOrm.id == job_id))
        assert job.error_code == "VIDEO_GENERATION_PROFILE_UNAVAILABLE"
        assert job.usage_tokens_charged is None


def test_changed_payer_cannot_read_or_reissue_a_committed_image(hosted, monkeypatch):
    monkeypatch.setattr(openai_media, "image_upper_bound", lambda _: 256000)
    selection, _ = hosted_image_generation.prepare({"generation_mode": {"mode": "openai", "revision": 0}}, "One blue sail")
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "rotated")
    monkeypatch.setattr(openai_media, "read_operation", lambda *_a, **_kw: pytest.fail("No network with a changed payer"))
    with error(media.UNKNOWN):
        hosted_image_generation.exchange(str(uuid4()), selection, "https://gitsell.tech/api/v1")


def test_hosted_capabilities_show_only_the_authenticated_mode(hosted, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from postbridge.api.service_auth import require_service_tenant
    from postbridge.api.video_studio import build_router

    monkeypatch.setenv("CORE_SERVICE_TOKEN", "fixture-service")
    monkeypatch.setattr(openai_media, "available_profiles", lambda _: pytest.fail("Hosted capability read must be local"))
    app = FastAPI()
    app.include_router(build_router("/videos", require_service_tenant))
    trusted = {"Authorization": "Bearer fixture-service", "X-Tenant-Id": str(uuid4())}
    client = TestClient(app)

    def read(mode, revision="2"):
        return client.get("/videos/capabilities", headers={**trusted,
            "X-Postbridge-Video-Generation-Mode": mode, "X-Postbridge-Video-Generation-Revision": revision}).json()

    openai_caps = read("openai")
    assert openai_caps["speech_enabled"] and openai_caps["generated_media"]
    assert openai_caps["speech_languages"] == ["ru", "en"] and openai_caps["speech_voices"] == []
    assert {row["provider"] for rows in openai_caps["generation_profiles"].values() for row in rows} == {"openai"}
    gemini_caps = read("gemini")
    assert gemini_caps["speech_enabled"] and gemini_caps["speech_voices"] == ["Kore", "Charon", "Puck"]
    assert {row["provider"] for rows in gemini_caps["generation_profiles"].values() for row in rows} == {"google"}
    assert read("openai", "-1")["generation_profiles"] == {"image": [], "speech": []}
    monkeypatch.delenv("CORE_SERVICE_TOKEN")
    assert not read("openai")["speech_enabled"]
    monkeypatch.setenv("CORE_SERVICE_TOKEN", "fixture-service")
    monkeypatch.setenv("VIDEO_OPENAI_MEDIA_ENABLED", "0")
    assert not read("openai")["speech_enabled"]
    assert read("gemini")["speech_enabled"]
