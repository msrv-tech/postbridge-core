"""An optional exact storyboard count is enforced before image generation."""
from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from postbridge.domain.errors import PostbridgeError
from postbridge.models.domain import AgentRunOrm, VideoAgentExecutionOrm
from postbridge.services import video_autopilot
from postbridge.services.video_auto_publication import assert_policy
from postbridge.services.video_schedules import (
    create_video_agent_task, enqueue_video_agent_run, synchronize_video_agent_runs, template_hash, update_video_agent_task,
)
from postbridge.services.video_studio import VideoCreate, create_project, get_project
from postbridge.workers import video_schedule_tasks, video_tasks
from tests.test_video_auto_publication import automatic  # noqa: F401
from tests.test_video_autopilot import auto, request  # noqa: F401
from tests.test_video_bridges import ready, publication  # noqa: F401
from tests.test_video_generation_profiles import funded  # noqa: F401
from tests.test_video_image_readback import _install_transport
from tests.test_video_openai_media import PROFILE, _catalogue, _example
from tests.test_video_schedules import scheduled  # noqa: F401
from tests.test_video_speech import speech, variant  # noqa: F401
from tests.test_video_studio import state  # noqa: F401


def _storyboard(count, total):
    return {"scenes": [
        {"duration_seconds": total / count, "caption": f"Scene {index + 1}",
         "image_prompt": f"A fictional greenhouse, panel {index + 1}",
         "narration_text": f"Библиотека открыта, часть {index + 1}.",
         "generation_kind": "image"}
        for index in range(count)
    ], "publication": {"title": "Seed Library", "description": "Open for visitors."}}


def _reply(count, total=10):
    return {"usage": {"total_tokens": 10},
            "choices": [{"message": {"content": json.dumps(_storyboard(count, total))}}]}


@pytest.mark.parametrize("value", [0, 7, True, 5.0, "5"])
def test_storyboard_count_is_a_strict_integer_in_the_supported_range(value):
    video = request().model_dump()
    with pytest.raises(ValidationError):
        VideoCreate.model_validate({**video, "storyboard_scene_count": value})
    assert "storyboard_scene_count" not in VideoCreate.model_validate(video).model_dump()


def test_scene_count_needs_autopilot_and_a_possible_duration():
    video = request().model_dump()
    with pytest.raises(ValidationError, match="requires autopilot"):
        VideoCreate.model_validate({**video, "mode": "manual", "storyboard_scene_count": 5})
    with pytest.raises(ValidationError, match="cannot fit"):
        VideoCreate.model_validate({**video, "duration_seconds": 17, "storyboard_scene_count": 1})


def _run_project(auto, monkeypatch, responses, *, scene_count=5, budget=1000):
    db, tenant, *_ = auto
    calls = []

    def gateway(path, body, key):
        assert path.endswith("/bounded/chat/completions"), "Invalid storyboard must stop before media"
        schema = body["response_format"]["json_schema"]["schema"]["properties"]["scenes"]
        assert (schema["minItems"], schema["maxItems"]) == (scene_count, scene_count)
        calls.append((key, body["max_units"], body["messages"]))
        return _reply(next(responses))

    monkeypatch.setattr(video_autopilot, "gateway_json", gateway)
    body = VideoCreate.model_validate({
        **request().model_dump(), "storyboard_scene_count": scene_count, "billing_budget_units": budget,
    })
    project = create_project(db, tenant, body)
    assert project["current"]["storyboard_scene_count"] == scene_count
    video_tasks.process_video_job.run(project["current"]["job_id"])
    db.expire_all()
    current = get_project(db, tenant, project["id"])["current"]
    video_tasks.process_video_job.run(project["current"]["job_id"])
    return current, calls


def test_four_and_six_rejected_with_one_correction_and_no_media(auto, monkeypatch):
    current, calls = _run_project(auto, monkeypatch, iter([4, 6]))
    assert len(calls) == 2 and calls[0][0].endswith(":storyboard") and calls[1][0].endswith(":storyboard:retry")
    assert calls[0][1] - calls[1][1] == 10
    assert "exactly 5 scenes (received 4)" in calls[1][2][-1]["content"]
    assert current["error_code"] == "VIDEO_AI_INVALID_STORYBOARD"
    assert current["status"] == "failed" and current["usage"]["tokens_charged"] == 20
    assert [attempt["state"] for attempt in current["storyboard_attempts"]] == ["invalid", "invalid"]


def test_scene_count_correction_cannot_exceed_budget(auto, monkeypatch):
    current, calls = _run_project(auto, monkeypatch, iter([6]), budget=10)
    assert len(calls) == 1 and calls[0][1] == 10
    assert current["error_code"] == "VIDEO_BUDGET_EXHAUSTED"
    assert current["usage"]["tokens_charged"] == 10


def test_scheduled_correction_creates_five_openai_frames_and_speech_with_same_consent(
    automatic, auto, monkeypatch,
):
    db, tenant, _, _, bridge, _, task = automatic
    monkeypatch.setenv("VIDEO_OPENAI_MEDIA_ENABLED", "1")
    monkeypatch.setenv("VIDEO_AI_SELFHOST_BUDGET_UNITS", "550000")
    monkeypatch.setenv("VIDEO_SPEECH_ENABLED", "1")
    monkeypatch.setenv("AI_GATEWAY_BASE_URL", "https://gitsell.ru/api/v1")
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "synthetic-gateway-token")
    monkeypatch.setattr(video_schedule_tasks, "SESSION_LOCAL", video_tasks.SESSION_LOCAL)
    from postbridge.services import video_subtitles
    monkeypatch.setattr(video_subtitles, "align_words", lambda *_: [])
    template = json.loads(task.task_config_json)
    consent = template["auto_publication"]
    template.update(max_units_per_run=550000, count=1, variants=[])
    template["video"].update(mode="autopilot", scenes=[], duration_seconds=10, language="ru",
                             narration_enabled=True, generation_profile=PROFILE, storyboard_scene_count=5)
    update_video_agent_task(db, tenant_id=tenant, task_id=task.id, expected_hash=template_hash(task),
        goal_text=task.goal_text, schedule_cron=task.schedule_cron, timezone=task.timezone,
        task_config=template, created_by=task.created_by)
    task.next_run_at = datetime.now(UTC) - timedelta(seconds=1)
    run = enqueue_video_agent_run(db, tenant_id=tenant, task_id=task.id, scheduled=True)
    db.commit()
    execution = db.get(VideoAgentExecutionOrm, run.id)
    snapshot = execution.input_snapshot
    assert snapshot["auto_publication"] == consent == assert_policy(db, tenant, execution).model_dump()
    assert snapshot["max_units_per_run"] == 550000 and snapshot["video"]["storyboard_scene_count"] == 5
    assert consent["bridge_ids"] == [bridge.id]

    steps = []
    calls = []

    def text_gateway(path, body, key):
        assert path.endswith("/bounded/chat/completions")
        schema = body["response_format"]["json_schema"]["schema"]["properties"]["scenes"]
        assert (schema["minItems"], schema["maxItems"]) == (5, 5)
        steps.append(key)
        assert not calls
        return _reply(6 if len(steps) == 1 else 5)

    def media_gateway(response_request):
        path = response_request.url.path
        if path.endswith("/capabilities"):
            return httpx.Response(200, json=_catalogue())
        assert response_request.method == "POST"
        assert len(steps) == 2
        stage = "image" if "/images/" in path else "speech"
        key = response_request.headers["X-Correlation-Id"]
        body = json.loads(response_request.content)
        assert key not in [ident for ident, _ in calls]
        assert body["model"] == PROFILE[stage]["model"]
        if stage == "speech":
            assert (body["voice"], body["language"]) == ("cedar", "ru-RU")
        calls.append((key, stage))
        return httpx.Response(200, json=_example(stage, key, body))

    monkeypatch.setattr(video_autopilot, "gateway_json", text_gateway)
    _install_transport(monkeypatch, media_gateway)
    video_schedule_tasks.prepare_video_agent_run.run(run.id)
    db.expire_all()
    project = get_project(db, tenant, execution.project_id)
    job = project["current"]["job_id"]
    video_tasks.process_video_job.run(job)
    video_tasks.process_video_job.run(job)
    db.expire_all()
    synchronize_video_agent_runs(db)
    db.commit()
    current = get_project(db, tenant, project["id"])["current"]
    assert current["status"] == "succeeded", current
    assert db.get(AgentRunOrm, run.id).status == "awaiting_review"
    assert len(current["scenes"]) == current["storyboard_scene_count"] == 5
    assert current["output_duration_seconds"] == pytest.approx(10, abs=1)
    assert all(scene["speech_asset_id"] and scene["narration_text"] for scene in current["scenes"])
    assert current["publication"] == _storyboard(5, 10)["publication"]
    assert [stage for _, stage in calls] == ["image"] * 5 + ["speech"] * 5
    assert current["usage"]["tokens_charged"] == 20 + 10 * 137


def test_schedule_omission_preserves_count_and_explicit_null_clears_future_runs(funded):
    db, tenant, _, _, channel = funded
    key, goal = str(uuid4()), "Synthetic schedule"
    template = {"request_key": key, "video": {"request_key": key, "brief": goal, "mode": "autopilot",
        "duration_seconds": 27, "storyboard_scene_count": 5}, "max_units_per_run": 550000}
    task = create_video_agent_task(db, tenant_id=tenant, channel_id=channel, goal_text=goal,
        schedule_cron="0 9 * * *", timezone="UTC", task_config=template, created_by="owner",
        autonomy_mode="draft_approval", max_candidates_per_run=1)
    run = enqueue_video_agent_run(db, tenant_id=tenant, task_id=task.id)
    db.commit()

    def edit(config):
        return update_video_agent_task(db, tenant_id=tenant, task_id=task.id, expected_hash=template_hash(task),
            goal_text=goal, schedule_cron=task.schedule_cron, timezone=task.timezone, task_config=config, created_by="owner")

    submitted = {**template, "video": {key: value for key, value in template["video"].items() if key != "storyboard_scene_count"}}
    assert json.loads(edit(submitted).task_config_json)["video"]["storyboard_scene_count"] == 5
    submitted["video"]["storyboard_scene_count"] = None
    assert "storyboard_scene_count" not in json.loads(edit(submitted).task_config_json)["video"]
    assert db.get(VideoAgentExecutionOrm, run.id).input_snapshot["video"]["storyboard_scene_count"] == 5


def test_missing_count_retains_six_scene_schema_on_old_snapshot(auto, monkeypatch):
    db, tenant, *_ = auto
    schemas = []

    def gateway(path, body, key):
        if path.endswith("/bounded/chat/completions"):
            schema = body["response_format"]["json_schema"]["schema"]["properties"]["scenes"]
            schemas.append((schema["minItems"], schema["maxItems"]))
            return _reply(6)
        pytest.fail("The exhausted synthetic budget must stop media")

    monkeypatch.setattr(video_autopilot, "gateway_json", gateway)
    payload = VideoCreate.model_validate({**request().model_dump(), "billing_budget_units": 10})
    project = create_project(db, tenant, payload)
    video_tasks.process_video_job.run(project["current"]["job_id"])
    db.expire_all()
    current = get_project(db, tenant, project["id"])["current"]
    assert "storyboard_scene_count" not in current
    assert schemas == [(1, 6)] and current["storyboard_attempts"][0]["state"] == "done"
    assert current["error_code"] == "VIDEO_BUDGET_EXHAUSTED"


def test_cached_storyboard_count_mismatch_stops_before_materializing(tmp_path):
    engine = object.__new__(video_autopilot.VideoAutopilot)
    engine.progress = {}
    engine.paid_step = lambda *_a, **_kw: _storyboard(6, total=10)
    engine.materialize = lambda *_a, **_kw: pytest.fail("Invalid checkpoint must not materialize")
    with pytest.raises(PostbridgeError) as error:
        engine.produce(brief="Synthetic", options={"storyboard_scene_count": 5, "language": "en",
            "duration_seconds": 10, "style": ""}, input_scenes=[], directory=tmp_path, on_stage=lambda _: None)
    assert error.value.code == "VIDEO_AI_INVALID_STORYBOARD"


def _verified_subject(asset):
    return {
        "subject": {"id": "fixture-item", "title": "Stoneware vessel", "date": {"text": "1915"},
                    "object_type": "ceramic vessel", "creator": "Fixture maker"},
        "frames": [{"asset_id": asset, "subject_id": "fixture-item", "creator": "Fixture maker",
                    "credit": "Fixture collection", "license": "CC0",
                    "rights_evidence": {"license": "CC0"}, "record_url": "https://fixtures.invalid/item"}],
    }


def test_legacy_subject_receipt_remains_readable_without_new_render(speech):
    from postbridge.models.domain import VideoProductionJobOrm
    from postbridge.services.material_selections import publication_caption
    from postbridge.services.video_speech import VoiceVariantRequest, create_voice_variant

    db, tenant, _, material, _, calls = speech
    asset_id = material["media_asset_id"]
    selection = _verified_subject(asset_id)
    body = VideoCreate(brief="Explain the stored record", request_key=str(uuid4()), mode="autopilot",
                       duration_seconds=20, storyboard_scene_count=5, scenes=[{"asset_id": asset_id}])
    with pytest.raises(PostbridgeError) as invalid:
        create_project(db, tenant, body, material_selection=selection)
    assert invalid.value.code == "VIDEO_MATERIAL_REVIEW_REQUIRED"
    db.rollback()
    # Build an already committed queued revision as it came from the previous release.
    pending = create_project(db, tenant, body)
    job = db.get(VideoProductionJobOrm, pending["current"]["job_id"])
    job.progress_json = {**job.progress_json, "material_selection": selection}
    db.commit()
    video_tasks.process_video_job.run(job.id)
    db.expire_all()
    assert db.get(VideoProductionJobOrm, job.id).progress_json["material_selection"] == selection
    assert get_project(db, tenant, pending["id"])["current"]["error_code"] == "VIDEO_MATERIAL_REVIEW_REQUIRED"
    assert not calls

    # Legacy publication bytes and evidence are still readable before a new editing request.
    original = create_project(db, tenant, VideoCreate(brief="Stored video", request_key=str(uuid4()), scenes=[
        {"asset_id": asset_id, "duration_seconds": 2}]))
    video_tasks.process_video_job.run(original["current"]["job_id"])
    db.expire_all()
    historic = db.get(VideoProductionJobOrm, original["current"]["job_id"])
    assert historic.status == "succeeded"
    historic.progress_json = {**historic.progress_json, "material_selection": selection,
                              "publication": {"title": "Original title", "description": "Original catalogue facts"}}
    db.commit()
    current = get_project(db, tenant, original["id"])["current"]
    assert current["output_asset_id"] and current["publication"]["title"] == "Original title"
    credits = publication_caption(selection, "en", current["publication"]["description"])
    for field in ("creator", "credit", "license", "record_url"):
        assert selection["frames"][0][field] in credits
    with pytest.raises(PostbridgeError) as invalid:
        create_voice_variant(db, tenant, original["id"], VoiceVariantRequest(request_key=str(uuid4()),
            expected_version=1, source_version=1, language="en"))
    assert invalid.value.code == "VIDEO_MATERIAL_REVIEW_REQUIRED"
    assert not calls


@pytest.mark.parametrize(("duration", "scene_count", "outro"), [
    (10, 1, None),
    (20, 5, None),
    (20, 5, {"text_by_language": {"ru": "Вестник", "en": "The bulletin"}, "duration_seconds": 1.25}),
])
def test_verified_v2_renders_exact_localized_storyboard_with_optional_outro(speech, duration, scene_count, outro):
    from hashlib import sha256
    from postbridge.models.domain import MediaAssetOrm, VideoProductionJobOrm, VideoRevisionOrm
    from postbridge.services.video_auto_publication import episode_copy

    db, tenant, _, material, directory, calls = speech
    asset_id = material["media_asset_id"]
    path = directory / "storage" / db.get(MediaAssetOrm, asset_id).object_key
    original_bytes = path.read_bytes()
    frame = {"asset_id": asset_id, "sha256": sha256(original_bytes).hexdigest(), "creator": "Fixture maker",
             "credit": "Fixture collection", "license": "CC0", "record_url": "https://fixtures.invalid/item",
             "rights_evidence": {"license": "CC0"}}
    selection = {"frames": [frame], "verified_materials": {"version": "verified_materials.v2", "frame_facts": [
        {"asset_id": asset_id, "facts": {"title": "Stoneware vessel", "date.text": "1915", "creator": frame["creator"]}},
    ]}}
    body = VideoCreate(brief="Explain the verified record", request_key=str(uuid4()), mode="autopilot",
                       language="ru", duration_seconds=duration, storyboard_scene_count=scene_count,
                       narration_enabled=True, outro=outro, scenes=[{"asset_id": asset_id}])
    project = create_project(db, tenant, body, material_selection=selection)
    video_tasks.process_video_job.run(project["current"]["job_id"])
    db.expire_all()
    original = get_project(db, tenant, project["id"])
    english, _ = variant(speech, original, language="en")
    for language, result in (("ru", original["current"]), ("en", english["current"])):
        assert result["status"] == "succeeded", result
        assert result["language"] == language
        tail_seconds = outro["duration_seconds"] if outro else 0
        assert result["output_duration_seconds"] == pytest.approx(duration + tail_seconds, abs=0.15)
        if outro:
            assert result["outro"]["text_by_language"] == outro["text_by_language"]
        else:
            assert "outro" not in result
        assert [scene["asset_id"] for scene in result["scenes"]] == [asset_id] * scene_count
        assert sum(scene["duration_seconds"] for scene in result["scenes"]) == duration
        assert all(scene["speech_asset_id"] for scene in result["scenes"])
        job = db.get(VideoProductionJobOrm, result["job_id"])
        assert job.progress_json["material_selection"] == selection
        description = result["publication"]["description"]
        assert "1915" in description
        assert ("Дата по источнику" if language == "ru" else "Date as recorded") in description
        revision = db.get(VideoRevisionOrm, job.revision_id)
        title, caption = episode_copy(db, revision, "Local festival programme")
        assert title == "Stoneware vessel"
        assert "Local festival programme" in caption
        assert "Made with Postbridge" not in caption and "Сделано в Postbridge" not in caption
        for field in ("creator", "credit", "license", "record_url"):
            assert frame[field] in caption
    assert path.read_bytes() == original_bytes
    assert calls and all(path.endswith("/bounded/audio/generations") for path, _ in calls)


def test_two_verified_stills_reuse_order_for_a_different_editorial_project(tmp_path):
    a, b = str(uuid4()), str(uuid4())
    engine = object.__new__(video_autopilot.VideoAutopilot)
    engine.progress = {
        "steps": {"storyboard": {"publication_schema": True}},
        "material_selection": {
            "topic": "Public greenhouse records", "year": 1974,
            "frames": [
                {"asset_id": asset, "title": caption, "year": 1974, "catalog_date": "1974",
                 "place": "Harbor district", "license": "CC BY 4.0", "rights_evidence": {"verified": True}}
                for asset, caption in [(a, "Entrance"), (b, "Seed racks")]
            ],
        },
    }

    def text_only(name, path, body, parser, **kwargs):
        assert name == "storyboard" and path.endswith("/chat/completions")
        context = json.loads(body["messages"][-1]["content"])
        assert context["required_asset_order"] == [a, b, a, b]
        assert context["required_scene_durations_seconds"] == [5.75] * 4
        plan = {
            "scenes": [
                {"asset_id": asset, "duration_seconds": length, "caption": "Verified catalog photo"}
                for asset, length in zip([a, b, a, b], [5, 6, 6, 6], strict=True)
            ],
            "publication": {"title": "Greenhouse, 1974", "description": "Entrance and seed racks."},
        }
        return parser({"choices": [{"message": {"content": json.dumps(plan)}}]})

    engine.paid_step = text_only
    engine.materialize = lambda items, **kwargs: items
    scenes = engine.produce(brief="Public greenhouse records",
        options={"storyboard_scene_count": 4, "language": "en", "duration_seconds": 23, "style": ""},
        input_scenes=[{"asset_id": a}, {"asset_id": b}], directory=tmp_path, on_stage=lambda _: None)
    assert [scene["asset_id"] for scene in scenes] == [a, b, a, b]
    assert [scene["duration_seconds"] for scene in scenes] == [5.75] * 4
    assert engine.progress["publication"]["title"] == "Greenhouse, 1974"


@pytest.mark.parametrize("reason", ["would_drop_still", "foreign_still", "foreign_facts", "impossible_duration"])
def test_impossible_verified_still_plan_is_rejected_before_materialization(tmp_path, reason):
    asset = str(uuid4())
    second = str(uuid4())
    bundle = {
        "frames": [{"asset_id": asset, "sha256": "a" * 64, "rights_evidence": {"license": "CC0"}}],
        "verified_materials": {"version": "verified_materials.v2", "frame_facts": [
            {"asset_id": asset, "facts": {"title": "Stoneware vessel"}},
        ]},
    }
    allowed = [asset]
    duration = 10
    if reason == "would_drop_still":
        bundle["frames"].append({**bundle["frames"][0], "asset_id": second})
        bundle["verified_materials"]["frame_facts"].append({"asset_id": second, "facts": {"title": "Another vessel"}})
        allowed.append(second)
    elif reason == "foreign_still":
        allowed = [second]
    elif reason == "foreign_facts":
        bundle["verified_materials"]["frame_facts"][0]["asset_id"] = second
    else:
        duration = 16
    engine = object.__new__(video_autopilot.VideoAutopilot)
    engine.progress = {"material_selection": bundle}
    engine.paid_step = lambda *_a, **_kw: pytest.fail("The invalid selection must not call a provider")
    engine.materialize = lambda *_a, **_kw: pytest.fail("The invalid selection must not materialize")
    with pytest.raises(PostbridgeError) as error:
        engine.produce(brief="Verified record", options={"storyboard_scene_count": 1, "language": "en",
            "duration_seconds": duration, "style": ""}, input_scenes=[{"asset_id": item} for item in allowed],
            directory=tmp_path, on_stage=lambda _: None)
    assert error.value.code == ("MATERIAL_NOT_READY" if reason == "foreign_facts" else "VIDEO_AI_INVALID_STORYBOARD")
