"""A verified caption is screen copy; the voice batch retains its original evidence and reservation."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from postbridge.models.domain import MediaAssetOrm, VideoBatchItemOrm, VideoBatchOrm, VideoProductionJobOrm, VideoRevisionOrm
from postbridge.services.material_selections import publication_caption
from postbridge.services.verified_materials import verified_copy
from postbridge.services.video_batches import VoiceBatchCreate, create_voice_batch
from postbridge.services.video_studio import VideoCreate, VideoScene, create_project, job_usage, project_by_request
from postbridge.workers import video_batch_tasks, video_tasks
from tests.test_video_autopilot import auto
from tests.test_video_speech import speech
from tests.test_video_studio import state


def selection_for(asset_id, title, date, digest="a" * 64):
    frame = {"asset_id": asset_id, "sha256": digest, "rights_evidence": "https://rights.example.test/doc",
             "record_url": "https://archive.example.test/records/4711", "creator": "Original creator",
             "credit": "Original archive credit", "license": "https://creativecommons.org/publicdomain/zero/1.0"}
    return {"version": str(uuid4()), "frames": [frame], "verified_materials": {"version": "verified_materials.v2",
            "frame_facts": [{"asset_id": asset_id, "facts": {"title": title, "date.text": date}}]}}


@pytest.mark.parametrize(("language", "date", "label"), [
    ("ru", "1915", "Дата по источнику"),
    ("en", "circa 1880–1895", "Date as recorded"),
])
@pytest.mark.parametrize("old_length", [180, 181])
def test_verified_screen_copy_preserves_date_and_full_editorial_copy(language, date, label, old_length):
    suffix = f". {label} — {date}."
    title = "T" * (old_length - len(suffix))
    asset = str(uuid4())
    selection = selection_for(asset, title, date)
    scenes, publication = verified_copy(selection, language, [{"asset_id": asset, "duration_seconds": 5}])
    caption = VideoScene.model_validate(scenes[0]).caption
    assert len(caption) <= 180 and caption.endswith(f"{label} — {date}.")
    if old_length == 180:
        assert caption == title + suffix
    else:
        assert "…" in caption
        with pytest.raises(ValidationError) as rejected:
            VideoScene(asset_id=asset, caption=title + suffix)
        assert rejected.value.errors()[0]["type"] == "string_too_long"
    assert scenes[0]["narration_text"] == title
    assert publication == {"title": title, "description": title + suffix}
    rendered_copy = publication_caption(selection, language, publication["description"])
    for value in (title, date, "Original creator", "Original archive credit",
                  selection["frames"][0]["license"], selection["frames"][0]["record_url"]):
        assert value in rendered_copy


def test_pending_voice_batch_reuses_grant_and_recovers_184_character_scene(speech, monkeypatch, caplog):
    db, tenant, _, material, directory, provider_calls = speech
    asset_id = material["media_asset_id"]
    asset = db.get(MediaAssetOrm, asset_id)
    original_bytes = (directory / "storage" / asset.object_key).read_bytes()
    date, label = "1915", "Дата по источнику"
    suffix = f". {label} — {date}."
    title = "T" * (184 - len(suffix))
    old_caption = title + suffix
    long_scene = {"asset_id": asset_id, "duration_seconds": 6, "caption": old_caption,
                  "narration_text": title, "scene_id": "long-verified"}
    short_scene = {"asset_id": asset_id, "duration_seconds": 4, "caption": "Already valid",
                   "narration_text": "Existing narration", "scene_id": "existing-label"}
    selection = selection_for(asset_id, title, date, sha256(original_bytes).hexdigest())
    publication = {"title": title, "description": old_caption}
    with pytest.raises(ValidationError) as previous:
        VideoCreate(brief="Archive", request_key="bad-before-recovery", scenes=[long_scene, short_scene])
    error, = previous.value.errors()
    assert error["loc"] == ("scenes", 0, "caption") and error["ctx"]["max_length"] == 180

    original = create_project(db, tenant, VideoCreate(brief="Archive", request_key=str(uuid4()), language="ru",
        scenes=[{**long_scene, "caption": "Stored input"}, short_scene]), material_selection=selection)
    source = db.get(VideoProductionJobOrm, original["current"]["job_id"])
    source.status, source.stage, source.output_asset_id = "succeeded", "ready", asset_id
    source_progress = {"material_selection": selection, "scenes": [long_scene, short_scene],
                       "publication": publication, "steps": {"speech": {"state": "done", "units": 12_721}}}
    source.progress_json = source_progress
    db.commit()

    batch = create_voice_batch(db, tenant, original["id"], VoiceBatchCreate(request_key=str(uuid4()),
        expected_version=1, source_version=1, variants=[{"language": "en"}]))
    row = db.get(VideoBatchOrm, batch["id"])
    row.status, row.lease_until = "running", datetime.now(UTC) - timedelta(seconds=1)
    item = db.scalar(select(VideoBatchItemOrm).where(VideoBatchItemOrm.batch_id == row.id))
    item.payload_json = {**item.payload_json, "expected_version": 1, "source_version": 1}
    request_key = item.payload_json["request_key"]
    item_id, batch_id = item.id, row.id
    db.commit()

    monkeypatch.setattr(video_batch_tasks, "SESSION_LOCAL", video_tasks.SESSION_LOCAL)
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    monkeypatch.setenv("SAAS_BASE_URL", "https://hosting.example.test")
    monkeypatch.setenv("STATUS_EVENT_WEBHOOK_TOKEN", "test-token")
    reservation = str(uuid4())
    granted_calls = []

    def authorize(request):
        assert request.url.path == "/internal/video/reserve-batch-item"
        assert request.headers["X-Core-Event-Token"] == "test-token"
        body = json.loads(request.content)
        assert body == {"tenant_id": tenant, "batch_id": batch_id, "item_id": item_id}
        granted_calls.append(body)
        return httpx.Response(200, json={"reservation_id": reservation, "limit_units": 70_000})

    client = httpx.Client
    with monkeypatch.context() as transport:
        transport.setattr(video_batch_tasks.httpx, "Client",
                          lambda **kwargs: client(transport=httpx.MockTransport(authorize), **kwargs))
        video_batch_tasks.advance_video_batch.run(batch_id)
        db.expire_all()
        queued = db.get(VideoBatchItemOrm, item_id)
        assert queued.status == "running", caplog.text
        revision_id = queued.revision_id
        video_batch_tasks.advance_video_batch.run(batch_id)
    db.expire_all()

    assert len(granted_calls) == 1 and not provider_calls
    assert db.get(VideoBatchItemOrm, item_id).revision_id == revision_id
    result = project_by_request(db, tenant, request_key)["requested_revision"]
    assert result["id"] == revision_id and result["version"] == 2 and result["language"] == "en"
    revised = db.get(VideoRevisionOrm, revision_id)
    assert len(revised.scenes[0]["caption"]) <= 180 and date in revised.scenes[0]["caption"]
    assert [scene["asset_id"] for scene in revised.scenes] == [asset_id, asset_id]
    assert [scene["duration_seconds"] for scene in revised.scenes] == [6, 4]
    assert revised.scenes[0]["narration_text"] == title
    assert revised.scenes[1]["caption"] == short_scene["caption"]
    assert revised.production_options["source_publication"] == publication
    new_job = db.get(VideoProductionJobOrm, result["job_id"])
    assert job_usage(new_job)["reservation_id"] == reservation and job_usage(new_job)["tokens_charged"] == 0
    assert new_job.progress_json["material_selection"] == selection
    assert db.get(VideoProductionJobOrm, source.id).progress_json == source_progress
    assert job_usage(source)["tokens_charged"] == 12_721
    assert db.scalar(select(func.count()).select_from(VideoProductionJobOrm)) == 2
    assert (directory / "storage" / asset.object_key).read_bytes() == original_bytes
