"""A localized script can echo request fields only with their original values."""
import json
from uuid import uuid4

import pytest

from postbridge.models.domain import VideoProductionJobOrm
from postbridge.services import video_autopilot
from postbridge.services.video_studio import VideoCreate, create_project, get_project
from postbridge.workers import video_tasks
from tests.test_video_autopilot import auto
from tests.test_video_speech import speech, variant
from tests.test_video_studio import state


@pytest.mark.parametrize(("change", "error"), [
    ("matching", None),
    ("wrong_language", "VIDEO_INVALID_TRANSLATION"),
    ("null_language", "VIDEO_INVALID_TRANSLATION"),
    ("changed_duration", "VIDEO_INVALID_TRANSLATION"),
    ("string_duration", "VIDEO_INVALID_TRANSLATION"),
    ("boolean_duration", "VIDEO_INVALID_TRANSLATION"),
    ("reordered_durations", "VIDEO_INVALID_TRANSLATION"),
    ("missing_scene", "VIDEO_INVALID_TRANSLATION"),
    ("extra_scene_field", "VIDEO_AI_INVALID_STORYBOARD"),
    ("extra_root_field", "VIDEO_AI_INVALID_STORYBOARD"),
    ("wrong_year", "VIDEO_INVALID_TRANSLATION"),
    ("unverified_year", "VIDEO_INVALID_TRANSLATION"),
])
def test_multilingual_variant_checks_translation_echoes(speech, monkeypatch, change, error):
    session, tenant, _, material, _, calls = speech
    source = create_project(session, tenant, VideoCreate(
        brief="A reading room in 1974", request_key=str(uuid4()), language="en",
        scenes=[
            {"asset_id": material["media_asset_id"], "duration_seconds": 1,
             "caption": "Entrance", "narration_text": "The reading room entrance."},
            {"asset_id": material["media_asset_id"], "duration_seconds": 3,
             "caption": "Reading room", "narration_text": "The room opened in 1974."},
        ],
    ))
    source_job = source["current"]["job_id"]
    video_tasks.process_video_job.run(source_job)
    session.expire_all()
    original = get_project(session, tenant, source["id"])
    assert original["current"]["status"] == "succeeded"
    source_job_row = session.get(VideoProductionJobOrm, source_job)
    source_job_row.progress_json = {
        **source_job_row.progress_json,
        "publication": {"title": "The reading room, 1974", "description": "Inside the reading room."},
        "material_selection": {"year": 1974},
    }
    session.commit()

    mock_speech = video_autopilot.gateway_json
    translation_keys = []

    def gateway(path, body, correlation):
        if not path.endswith("/chat/completions"):
            return mock_speech(path, body, correlation)
        translation_keys.append(correlation)
        context = json.loads(body["messages"][-1]["content"])
        assert context["target_language"] == "ru"
        assert [scene["duration_seconds"] for scene in context["scenes"]] == [1, 3]
        result = {
            "target_language": "ru",
            "scenes": [
                {"caption": "Вход", "narration_text": "Вход в читальный зал.", "duration_seconds": 1},
                {"caption": "Зал", "narration_text": "Зал открыли в 1974 году.", "duration_seconds": 3},
            ],
            "publication": {"title": "Читальный зал, 1974", "description": "В читальном зале."},
        }
        match change:
            case "wrong_language":
                result["target_language"] = "en"
            case "null_language":
                result["target_language"] = None
            case "changed_duration":
                result["scenes"][0]["duration_seconds"] = 2
            case "string_duration":
                result["scenes"][0]["duration_seconds"] = "1"
            case "boolean_duration":
                result["scenes"][0]["duration_seconds"] = True
            case "reordered_durations":
                result["scenes"].reverse()
            case "missing_scene":
                result["scenes"].pop()
            case "extra_scene_field":
                result["scenes"][0]["asset_id"] = material["media_asset_id"]
            case "extra_root_field":
                result["provenance"] = {"year": 1974}
            case "wrong_year":
                result["publication"]["title"] = "Читальный зал, 1984"
            case "unverified_year":
                result["scenes"][0]["narration_text"] += " Снимок сделан в 1984 году."
        return {"usage_tokens_charged": 7, "choices": [{"message": {"content": json.dumps(result)}}]}

    monkeypatch.setattr(video_autopilot, "gateway_json", gateway)
    localized, _ = variant(speech, original, language="ru")
    current = localized["current"]
    job_id = current["job_id"]
    assert translation_keys == [f"video:{job_id}:translation"]
    step = session.get(VideoProductionJobOrm, job_id).progress_json["steps"]["translation"]
    assert step["units"] == 7
    if error:
        assert current["status"] == "failed"
        assert current["error_code"] == error
        assert step["state"] == "received"
        assert calls == []
    else:
        assert current["status"] == "succeeded"
        assert current["language"] == "ru"
        assert current["publication"]["title"] == "Читальный зал, 1974"
        assert current["publication"]["description"] == "В читальном зале."
        assert [scene["caption"] for scene in step["result"]["scenes"]] == ["Вход", "Зал"]
        assert [scene["duration_seconds"] for scene in current["scenes"]] == [2.25, 3]
        assert [scene["asset_id"] for scene in current["scenes"]] == [material["media_asset_id"]] * 2
        assert set(step["result"]) == {"scenes", "publication"}
        assert all(set(scene) == {"caption", "narration_text"} for scene in step["result"]["scenes"])
        assert current["usage"]["tokens_charged"] == 29
        assert len(calls) == 2

    video_tasks.process_video_job.run(job_id)
    assert translation_keys == [f"video:{job_id}:translation"]
    assert len(calls) == (0 if error else 2)
