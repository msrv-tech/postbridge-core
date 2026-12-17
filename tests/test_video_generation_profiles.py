"""Profile admission and a scheduled run with synthetic funded receipts."""

import base64
from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select

from postbridge.api.main import _status_code_for_error
from postbridge.domain.errors import ValidationError as VideoError
from postbridge.models.domain import AgentRunOrm, VideoAgentExecutionOrm, VideoProductionJobOrm
from postbridge.services import video_autopilot
from postbridge.services.video_schedules import (
    create_video_agent_task, enqueue_video_agent_run, synchronize_video_agent_runs, template_hash, update_video_agent_task,
    validate_template,
)
from postbridge.services.video_studio import VideoCreate, capabilities, get_project
from postbridge.workers import video_schedule_tasks, video_tasks
from tests.test_video_autopilot import auto  # noqa: F401
from tests.test_video_image_readback import _install_transport, _past_lease, _provider_id, _success
from tests.test_video_schedules import scheduled  # noqa: F401
from tests.test_video_studio import state  # noqa: F401


GOOGLE = {"image": {"provider": "google", "model": "gemini-2.5-flash-image"},
          "speech": {"provider": "google", "model": "gemini-2.5-flash-tts",
                     "voices_by_language": {"en": "Puck", "ru": "Charon"}}}
OPENAI = {"image": {"provider": "openai", "model": "gpt-image-2.6-flare"},
          "speech": {"provider": "openai", "model": "gpt-realtime-2.1-mini",
                     "voices_by_language": {"en": "cedar", "ru": "marin"}}}


@pytest.fixture
def funded(scheduled, auto, monkeypatch):
    monkeypatch.setenv("AI_GATEWAY_BASE_URL", "https://gitsell.ru/api/v1")
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "synthetic-gateway-token")
    monkeypatch.setenv("VIDEO_SPEECH_ENABLED", "1")
    from postbridge.services import video_subtitles
    monkeypatch.setattr(video_subtitles, "align_words", lambda *_: [])
    return scheduled


def schedule(state, profile, *, language="en"):
    db, tenant, _, _, channel = state
    key, goal = str(uuid4()), "Synthetic Seed Library"
    settings = {"request_key": key, "notify": False, "video": {
        "brief": goal, "request_key": key, "language": language, "mode": "autopilot", "duration_seconds": 10,
        "narration_enabled": True, "generation_profile": profile}}
    task = create_video_agent_task(db, tenant_id=tenant, channel_id=channel, goal_text=goal,
        schedule_cron="0 9 * * *", timezone="UTC", task_config=settings, created_by="owner",
        autonomy_mode="draft_approval", max_candidates_per_run=1)
    task.next_run_at = datetime.now(UTC) - timedelta(minutes=1)
    db.commit()
    return task


@pytest.mark.parametrize(("language", "opened", "voice"), [("en", "en-US", "Puck"), ("ru", "ru-RU", "Charon")])
def test_scheduled_profile_holds_models_and_language_with_original_image_readback(funded, monkeypatch, language, opened, voice):
    db, tenant, *_ = funded
    task = schedule(funded, GOOGLE, language=language)
    run = enqueue_video_agent_run(db, tenant_id=tenant, task_id=task.id, scheduled=True)
    db.commit()
    execution = db.get(VideoAgentExecutionOrm, run.id)
    assert execution.input_snapshot["video"]["generation_profile"] == GOOGLE
    assert execution.input_snapshot["video"]["language"] == language
    era = json.loads(task.task_config_json)
    era["video"].update(language="ru" if language == "en" else "en", generation_profile=None)
    task.task_config_json = json.dumps(era)
    db.commit()

    video_schedule_tasks.prepare_video_agent_run.run(run.id)
    video_schedule_tasks.prepare_video_agent_run.run(run.id)
    db.expire_all()
    project = get_project(db, tenant, execution.project_id)
    job = project["current"]["job_id"]
    assert project["current"]["generation_profile"] == GOOGLE
    correlation = f"video:{job}:image:0"
    calls = []

    def gateway(path, payload, key):
        calls.append((path, payload, key))
        assert payload["max_units"] > 0
        if path.endswith("/chat/completions"):
            storyboard = {"scenes": [{"duration_seconds": 10, "caption": "Catalogue", "image_prompt": "Seeds in a tray",
                                      "narration_text": "The collection is open."}],
                          "publication": {"title": "Seed library", "description": "Open for visitors."}}
            return {"usage": {"total_tokens": 10}, "choices": [{"message": {"content": json.dumps(storyboard)}}]}
        assert path == "/v1/bounded/audio/generations"
        assert (payload["model"], payload["language"], payload["voice"], payload["max_units"]) == (
            "gemini-2.5-flash-tts", opened, voice, 970)
        assert key == f"video:{job}:speech:0"
        return {"id": _provider_id(key), "usage_tokens_charged": 7,
                "audio": {"sample_rate": 24000, "channels": 1, "sample_width": 2,
                          "b64_pcm": base64.b64encode(b"\x00\x00" * 24000).decode()}}

    image_calls = []

    def images(request):
        assert request.url.host == "gitsell.ru"
        if request.method == "POST":
            body = json.loads(request.content)
            assert request.url.path == "/api/v1/bounded/images/generations"
            assert request.headers["X-Correlation-Id"] == correlation
            assert (body["model"], body["n"], body["response_format"], body["max_units"]) == (
                "gemini-2.5-flash-image", 1, "b64_json", 990)
            with video_tasks.SESSION_LOCAL() as check:
                marker = check.get(VideoProductionJobOrm, job).progress_json["steps"]["image:0"]
                assert marker["model"] == body["model"] and marker["correlation_id"] == correlation
            image_calls.append("POST")
            raise httpx.ReadTimeout("Lost paid response", request=request)
        assert request.url.path.endswith("/by-request/" + correlation)
        image_calls.append("GET")
        return httpx.Response(200, json=_success(correlation))

    monkeypatch.setattr(video_autopilot, "gateway_json", gateway)
    _install_transport(monkeypatch, images)
    video_tasks.process_video_job.run(job)
    _past_lease(db, job)
    video_tasks.process_video_job.run(job)
    video_tasks.process_video_job.run(job)
    db.expire_all()
    synchronize_video_agent_runs(db)
    db.commit()
    current = get_project(db, tenant, project["id"])["current"]
    assert db.get(AgentRunOrm, run.id).status == "awaiting_review"
    assert current["language"] == language and current["status"] == "succeeded", current
    assert current["usage"]["tokens_charged"] == 37 and not current["usage"]["uncertain"]
    assert len(calls) == 2 and image_calls == ["POST", "GET"]
    receipt, = current["image_operations"]
    assert receipt["request_key"] == correlation and receipt["billed_gt"] == 20
    assert receipt["provider_request_id"] == _provider_id(correlation)


@pytest.mark.parametrize("profile", [OPENAI, {"image": GOOGLE["image"], "speech": OPENAI["speech"]}])
def test_unavailable_openai_never_creates_a_schedule_or_provider_request(funded, monkeypatch, profile):
    db, *_ = funded
    monkeypatch.setattr(video_autopilot, "gateway_json", lambda *_: pytest.fail("unavailable profile called AI"))
    assert [entry["provider"] for entry in capabilities()["generation_profiles"]["image"]] == ["google"]
    with pytest.raises(VideoError) as error:
        schedule(funded, profile)
    assert error.value.code == "VIDEO_GENERATION_PROFILE_UNAVAILABLE"
    assert _status_code_for_error(error.value) == 409
    assert db.scalar(select(func.count()).select_from(AgentRunOrm)) == 0


def test_invalid_voice_raises_422_without_provider(funded):
    wrong = {"speech": {**GOOGLE["speech"], "voices_by_language": {"en": "cedar"}}}
    with pytest.raises(VideoError) as error:
        schedule(funded, wrong)
    assert error.value.code == "VIDEO_GENERATION_PROFILE_INCOMPATIBLE"
    assert _status_code_for_error(error.value) == 422


def test_deactivated_profile_fails_due_run_without_reserving_or_calling_provider(funded, monkeypatch):
    db, tenant, *_ = funded
    task = schedule(funded, GOOGLE)
    monkeypatch.setenv("VIDEO_IMAGE_MODEL", "new-unverified-model")
    run = enqueue_video_agent_run(db, tenant_id=tenant, task_id=task.id, scheduled=True)
    db.commit()
    monkeypatch.setattr(video_schedule_tasks, "callback", lambda *_: pytest.fail("unexpected reservation"))
    monkeypatch.setattr(video_autopilot, "gateway_json", lambda *_: pytest.fail("unexpected provider"))
    video_schedule_tasks.prepare_video_agent_run.run(run.id)
    db.refresh(run)
    assert run.status == "failed" and run.error_code == "VIDEO_GENERATION_PROFILE_UNAVAILABLE"
    assert db.scalar(select(func.count()).select_from(VideoProductionJobOrm)) == 0


def test_schedule_patch_inherits_omission_but_explicit_null_clears_and_hash_fences(funded):
    db, tenant, *_ = funded
    task = schedule(funded, GOOGLE)
    settings = json.loads(task.task_config_json)
    del settings["video"]["generation_profile"]
    before = template_hash(task)
    values = {"tenant_id": tenant, "task_id": task.id, "expected_hash": before, "goal_text": task.goal_text,
              "schedule_cron": "0 10 * * *", "timezone": "UTC", "created_by": "owner"}
    update_video_agent_task(db, task_config=settings, **values)
    db.commit()
    assert json.loads(task.task_config_json)["video"]["generation_profile"] == GOOGLE
    settings["video"]["generation_profile"] = None
    with pytest.raises(VideoError) as error:
        update_video_agent_task(db, task_config=settings, **values)
    assert error.value.code == "VIDEO_VERSION_CONFLICT"
    update_video_agent_task(db, task_config=settings, **{**values, "expected_hash": template_hash(task)})
    db.commit()
    assert "generation_profile" not in json.loads(task.task_config_json)["video"]
    plain = {"brief": "Legacy", "request_key": "legacy123"}
    assert VideoCreate(**plain, generation_profile=None).model_dump() == VideoCreate(**plain).model_dump()


@pytest.mark.parametrize(("video_update", "variants"), [
    ({"generated_visuals": "video"}, []),
    ({"language": "en", "generation_profile": {"speech": {**GOOGLE["speech"], "voices_by_language": {"ru": "Kore"}}}}, []),
    ({"language": "ru", "generation_profile": {"speech": {**GOOGLE["speech"], "voices_by_language": {"ru": "Kore"}}}},
     [{"language": "en"}]),
])
def test_schedule_reports_exact_incompatible_combination(video_update, variants):
    config = {"request_key": "fixture-profile", "variants": variants, "video": {
        "brief": "Fixture", "request_key": "fixture-profile", "mode": "autopilot", "generation_profile": GOOGLE,
        **video_update,
    }}
    with pytest.raises(VideoError) as error:
        validate_template(config, "Fixture")
    assert error.value.code == "VIDEO_GENERATION_PROFILE_INCOMPATIBLE"
    assert _status_code_for_error(error.value) == 422
