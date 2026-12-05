"""Compound scene review and revision receipts against isolated PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Barrier
from uuid import uuid4
import wave

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from postbridge.api.main import app
from postbridge.db import Base, ENGINE, SESSION_LOCAL, init_db
from postbridge.models.domain import (
    AgentRunOrm, AgentTaskOrm, ChannelOrm, ContentItemOrm, MaterialSelectionOrm, MediaAssetOrm,
    TenantOrm, VideoMaterialOrm, VideoProductionJobOrm, VideoProjectOrm, VideoRevisionOrm, VideoSpeechAssetOrm,
)
from postbridge.services import video_studio as studio
from postbridge.services.video_media import inspect_media
from postbridge.services.video_post_drafts import PrepareVideoPost, prepare_post_draft
from postbridge.workers.video_tasks import process_video_job
from tests.test_video_studio import PNG


def add_asset(db, tenant, storage, kind="photo"):
    asset_id = str(uuid4())
    ext, mime = {"photo": ("png", "image/png"), "video": ("mp4", "video/mp4"), "speech": ("wav", "audio/wav")}[kind]
    path = storage / f"{asset_id}.{ext}"
    if kind == "speech":
        with wave.open(str(path), "wb") as stream:
            stream.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
            stream.writeframes(b"\x00\x00" * 2400)
    else:
        path.write_bytes(PNG)
    db.add(MediaAssetOrm(id=asset_id, tenant_id=tenant, object_key=path.name, content_type=mime,
                         byte_size=path.stat().st_size))
    db.flush()
    if kind == "photo":
        db.add(VideoMaterialOrm(asset_id=asset_id, tenant_id=tenant, name="Fixture", metadata_json={"kind": "image"}))
    return asset_id


def catalogue_frame(asset_id, name):
    return {"asset_id": asset_id, "record_url": f"https://catalogue.example.test/{name}",
            "license": "https://creativecommons.org/licenses/by/4.0", "creator": f"Creator {name}", "credit": f"Credit {name}"}


def catalogue_selection(db, tenant, frames):
    channel = ChannelOrm(id=str(uuid4()), tenant_id=tenant, platform="postbridge", kind="source",
                         title="Fixture catalogue source", status="connected")
    db.add(channel)
    db.flush()
    task = AgentTaskOrm(id=str(uuid4()), tenant_id=tenant, channel_id=channel.id,
                        mode="topic_scout", status="active", goal_text="Verified media")
    db.add(task)
    db.flush()
    run = AgentRunOrm(id=str(uuid4()), tenant_id=tenant, channel_id=channel.id, agent_task_id=task.id,
                      graph_name="material_selection", status="completed")
    db.add(run)
    db.flush()
    snapshot = {"version": run.id, "frames": frames}
    db.add(MaterialSelectionOrm(id=run.id, tenant_id=tenant, source_task_id=task.id,
                                edition_key=str(uuid4()), snapshot=snapshot))
    db.flush()
    return snapshot


@pytest.fixture
def episode(monkeypatch, tmp_path):
    monkeypatch.setenv("VIDEO_STUDIO_ENABLED", "true")
    monkeypatch.setenv("MEDIA_STORAGE_TYPE", "local")
    monkeypatch.setenv("MEDIA_STORAGE_PATH", str(tmp_path))
    monkeypatch.setenv("MEDIA_BASE_URL", "https://media.example.test/media")
    Base.metadata.drop_all(ENGINE)
    init_db()
    tenant, other = str(uuid4()), str(uuid4())
    with SESSION_LOCAL() as db:
        db.add_all([TenantOrm(id=tenant, name="Studio London"), TenantOrm(id=other, name="Studio Toronto")])
        db.flush()
        assets = {name: add_asset(db, tenant, tmp_path) for name in ("intro", "demo", "final", "insert", "plain")}
        assets["foreign"] = add_asset(db, other, tmp_path)
        speech = add_asset(db, tenant, tmp_path, "speech")
        db.add(VideoSpeechAssetOrm(asset_id=speech, tenant_id=tenant, cache_key="saved-not-current-cache-key",
            text_hash=sha256(b"Existing audio").hexdigest(), sample_count=2400,
            alignment_json={"words": [{"text": "Existing", "start": 0.0, "end": 0.06}]}))
        original = catalogue_selection(db, tenant, [catalogue_frame(assets[name], name) for name in ("intro", "demo", "final")])
        catalogue_selection(db, tenant, [catalogue_frame(assets["insert"], "insert")])
        # Exact same asset string in another tenant's catalogue must add no credits.
        catalogue_selection(db, other, [catalogue_frame(assets["plain"], "unrelated")])
        scenes = [
            {"scene_id": "intro", "asset_id": assets["intro"], "duration_seconds": 2, "caption": "Opening"},
            {"scene_id": "demo", "asset_id": assets["demo"], "duration_seconds": 2, "caption": "Demonstration",
             "narration_text": "Existing audio", "speech_asset_id": speech},
            {"scene_id": "final", "asset_id": assets["final"], "duration_seconds": 2, "caption": "Closing"},
        ]
        project = studio.create_project(db, tenant, studio.VideoCreate(brief="Private UK fixture",
            request_key="first-fixture", scenes=scenes, language="en"), material_selection=original)
        job = db.get(VideoProductionJobOrm, project["current"]["job_id"])
        job.progress_json = {**job.progress_json, "scenes": scenes}
        job.output_asset_id = add_asset(db, tenant, tmp_path, "video")
        job.status = "succeeded"
        db.commit()
    with TestClient(app) as _client:
        # The application lifespan uses the already isolated database.
        yield _client, tenant, other, project["id"], assets, speech, tmp_path


def headers(tenant):
    return {"Authorization": "Bearer svc-test-secret", "X-Tenant-Id": tenant}


def endpoint(project):
    return f"/internal/service/videos/{project}/scene-edits"


def preview(client, tenant, project, version, operations):
    return client.post(endpoint(project) + "/preview", headers=headers(tenant),
                       json={"expected_version": version, "operations": operations})


def confirm(client, tenant, project, preview_response, operations, *, key="first-edit", **extra):
    return client.post(endpoint(project), headers=headers(tenant),
        json={"expected_version": preview_response["expected_version"], "operations": operations,
              "request_key": key, "preview_hash": preview_response["preview_hash"], **extra})


def assert_counts(project_id, revisions, jobs):
    with SESSION_LOCAL() as db:
        assert db.get(VideoProjectOrm, project_id).current_version == revisions
        assert db.scalar(select(func.count()).select_from(VideoRevisionOrm).where(
            VideoRevisionOrm.project_id == project_id)) == revisions
        assert db.scalar(select(func.count()).select_from(VideoProductionJobOrm).join(VideoRevisionOrm).where(
            VideoRevisionOrm.project_id == project_id)) == jobs


def test_compound_edit_creates_one_version_and_credits_the_rendered_frames(episode):
    client, tenant, _, project, assets, speech, storage = episode
    with SESSION_LOCAL() as db:
        old = prepare_post_draft(db, tenant, project, PrepareVideoPost(expected_version=1, caption="Original post"))
    operations = [
        {"op": "remove", "scene_id": "intro"},
        {"op": "insert", "after_scene_id": "demo", "scene": {"asset_id": assets["insert"], "duration_seconds": 2}},
        {"op": "move", "scene_id": "final", "after_scene_id": None},
    ]
    first = preview(client, tenant, project, 1, operations)
    assert first.status_code == 200, first.text
    diff = first.json()
    assert preview(client, tenant, project, 1, operations).json() == diff
    assert diff["order_before"] == ["intro", "demo", "final"]
    inserted_id = diff["order_after"][2]
    assert diff["order_after"] == ["final", "demo", inserted_id]
    assert diff["duration_seconds_before"] == diff["duration_seconds_after"] == 6
    by_id = {change["scene_id"]: change for change in diff["changes"]}
    assert by_id["intro"]["after"] is None
    assert by_id[inserted_id]["before"] is None
    assert by_id[inserted_id]["after"]["attributions"][0]["credit"] == "Credit insert"
    assert diff["production"]["narration_enabled"] is False
    assert_counts(project, 1, 1)

    applied = confirm(client, tenant, project, diff, operations)
    assert applied.status_code == 201, applied.text
    receipt = applied.json()
    assert receipt["preview"] == diff and receipt["version"] == 2 and receipt["idempotent_replay"] is False
    assert_counts(project, 2, 2)
    assert confirm(client, tenant, project, diff, operations).json() == {**receipt, "idempotent_replay": True}
    assert_counts(project, 2, 2)

    with SESSION_LOCAL() as db:
        revision = db.get(VideoRevisionOrm, receipt["revision_id"])
        demo = revision.scenes[1]
        assert demo["scene_id"] == "demo" and demo["asset_id"] == assets["demo"]
        assert demo["narration_text"] == "Existing audio" and demo["speech_asset_id"] == speech
        assert revision.scenes[0]["asset_id"] == assets["final"]
        assert [row["credit"] for row in revision.production_options["frame_sources"]] == [
            "Credit final", "Credit demo", "Credit insert",
        ]

    process_video_job.run(receipt["job_id"])
    with SESSION_LOCAL() as db:
        job = db.get(VideoProductionJobOrm, receipt["job_id"])
        assert job.status == "succeeded", job.error_code
        assert job.progress_json["scenes"][1]["speech_asset_id"] == speech
        assert (storage / db.get(MediaAssetOrm, job.output_asset_id).object_key).stat().st_size > 0
        assert inspect_media(storage / db.get(MediaAssetOrm, job.output_asset_id).object_key)["has_audio"]
        new = prepare_post_draft(db, tenant, project, PrepareVideoPost(expected_version=2, caption="Edited post"))
        old_text = db.get(ContentItemOrm, old["content_item_id"]).body_markdown
        new_text = db.get(ContentItemOrm, new["content_item_id"]).body_markdown
        assert "Credit intro" in old_text and "Credit insert" not in old_text
        assert "Credit intro" not in new_text
        for surviving in ("demo", "final", "insert"):
            assert f"Credit {surviving}" in new_text
            assert f"https://catalogue.example.test/{surviving}" in new_text
        assert "Sources" in new_text and "creativecommons.org/licenses/by/4.0" in new_text


def test_effect_keeps_credit_and_replacing_asset_removes_only_its_credit(episode):
    client, tenant, _, project, assets, speech, _ = episode
    changes = [{"op": "update", "scene_id": "demo", "patch": {"duration_seconds": 3, "effect": "sepia"}}]
    diff = preview(client, tenant, project, 1, changes).json()
    assert diff["changes"][0]["before"]["attributions"] == diff["changes"][0]["after"]["attributions"]
    receipt = confirm(client, tenant, project, diff, changes).json()

    replacement = [{"op": "update", "scene_id": "demo", "patch": {"asset_id": assets["plain"]}}]
    diff2 = preview(client, tenant, project, 2, replacement).json()
    assert diff2["changes"][0]["before"]["attributions"][0]["credit"] == "Credit demo"
    assert diff2["changes"][0]["after"]["attributions"] == []
    assert diff2["changes"][0]["after"]["speech_asset_id"] == speech
    result = confirm(client, tenant, project, diff2, replacement, key="replace-asset")
    assert result.status_code == 201, result.text
    process_video_job.run(result.json()["job_id"])
    with SESSION_LOCAL() as db:
        new = prepare_post_draft(db, tenant, project, PrepareVideoPost(expected_version=3, caption="Replacement"))
        text = db.get(ContentItemOrm, new["content_item_id"]).body_markdown
        assert "Credit intro" in text and "Credit final" in text
        assert "Credit demo" not in text and "Credit unrelated" not in text
    assert receipt["revision_id"] != result.json()["revision_id"]
    assert confirm(client, tenant, project, diff, changes).json()["revision_id"] == receipt["revision_id"]


def test_legacy_revise_and_replay_keep_credits_for_unchanged_sources(episode):
    _, tenant, _, project_id, _, _, _ = episode
    with SESSION_LOCAL() as db:
        project = studio.get_project(db, tenant, project_id)
        scenes = [{key: value for key, value in scene.items() if key in studio.VideoScene.model_fields}
                  for scene in project["current"]["scenes"]]
        scenes[1]["effect"] = "vignette"
        payload = studio.VideoRevise(brief=project["brief"], request_key="legacy-edit",
                                    expected_version=1, scenes=scenes, language="en")
        result = studio.revise_project(db, tenant, project_id, payload)
        replay = studio.revise_project(db, tenant, project_id, payload)
        assert replay["requested_revision"]["id"] == result["current"]["id"]
    process_video_job.run(result["current"]["job_id"])
    with SESSION_LOCAL() as db:
        draft = prepare_post_draft(db, tenant, project_id, PrepareVideoPost(expected_version=2, caption="Legacy"))
        assert "Credit demo" in db.get(ContentItemOrm, draft["content_item_id"]).body_markdown


def test_read_only_preview_rejects_foreign_and_invalid_inputs(episode):
    client, tenant, other, project, assets, _, _ = episode
    removal = [{"op": "remove", "scene_id": "intro"}]
    foreign_project = preview(client, other, project, 1, removal)
    assert (foreign_project.status_code, foreign_project.json()["code"]) == (404, "VIDEO_PROJECT_NOT_FOUND")
    unauthorized = client.post(endpoint(project) + "/preview", json={"expected_version": 1, "operations": removal})
    assert unauthorized.status_code == 403
    foreign_asset = [{"op": "insert", "after_scene_id": "demo", "scene": {"asset_id": assets["foreign"]}}]
    invalid_asset = preview(client, tenant, project, 1, foreign_asset)
    assert (invalid_asset.status_code, invalid_asset.json()["code"]) == (404, "VIDEO_ASSET_NOT_FOUND")
    invalid = [
        [{"op": "remove", "scene_id": "missing"}],
        [*removal, {"op": "move", "scene_id": "final", "after_scene_id": "intro"}],
        [{"op": "move", "scene_id": "final", "after_scene_id": "final"}],
        [{"op": "remove", "scene_id": name} for name in ("intro", "demo", "final")],
        [{"op": "update", "scene_id": "demo", "patch": {"duration_seconds": 20}}],
        [{"op": "update", "scene_id": "demo", "patch": {"duration_seconds": 2}}],
    ]
    for operations in invalid:
        response = preview(client, tenant, project, 1, operations)
        assert (response.status_code, response.json()["code"]) == (422, "VIDEO_INVALID_EDIT"), response.text
    assert_counts(project, 1, 1)


def test_preview_hash_stale_version_and_replay_conflict(episode):
    client, tenant, _, project, _, _, _ = episode
    removal = [{"op": "remove", "scene_id": "intro"}]
    diff = preview(client, tenant, project, 1, removal).json()
    bad = confirm(client, tenant, project, {**diff, "preview_hash": "0" * 64}, removal)
    assert (bad.status_code, bad.json()["code"]) == (409, "VIDEO_PREVIEW_CONFLICT")
    assert_counts(project, 1, 1)

    assert confirm(client, tenant, project, diff, removal).status_code == 201
    stale = confirm(client, tenant, project, diff, removal, key="different-id")
    assert (stale.status_code, stale.json()["code"]) == (409, "VIDEO_VERSION_CONFLICT")
    altered = confirm(client, tenant, project, diff, [{"op": "remove", "scene_id": "demo"}])
    assert (altered.status_code, altered.json()["code"]) == (409, "VIDEO_REQUEST_CONFLICT")
    obsolete_scene = preview(client, tenant, project, 2, removal)
    assert (obsolete_scene.status_code, obsolete_scene.json()["code"]) == (422, "VIDEO_INVALID_EDIT")
    assert_counts(project, 2, 2)


@pytest.mark.parametrize("same_key", [False, True])
def test_concurrent_apply_has_one_revision(episode, same_key):
    client, tenant, _, project, _, _, _ = episode
    changes = [{"op": "remove", "scene_id": "intro"}]
    diff = preview(client, tenant, project, 1, changes).json()
    start = Barrier(2, timeout=5)

    def apply(index):
        start.wait()
        return confirm(client, tenant, project, diff, changes, key="same-key" if same_key else f"client-{index}")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(apply, range(2)))
    if same_key:
        assert [result.status_code for result in results] == [201, 201]
        a, b = [result.json() for result in results]
        assert (a["revision_id"], a["job_id"]) == (b["revision_id"], b["job_id"])
        assert sorted([a["idempotent_replay"], b["idempotent_replay"]]) == [False, True]
    else:
        assert sorted(result.status_code for result in results) == [201, 409]
        assert next(result.json()["code"] for result in results if result.status_code == 409) == "VIDEO_VERSION_CONFLICT"
    assert_counts(project, 2, 2)


def test_saved_legacy_scene_has_stable_id_and_a_second_workspace_can_edit(episode):
    client, _, other, _, assets, _, _ = episode
    with SESSION_LOCAL() as db:
        project = studio.create_project(db, other, studio.VideoCreate(
            request_key="second-workspace", brief="Canadian fixture", language="ru",
            scenes=[{"asset_id": assets["foreign"], "duration_seconds": 4}]))
        path = f"/internal/service/videos/{project['id']}"
        assert not db.get(VideoRevisionOrm, project["current"]["id"]).scenes[0].get("scene_id")
    stored_id = client.get(path, headers=headers(other)).json()["current"]["scenes"][0]["scene_id"]
    assert stored_id == client.get(path, headers=headers(other)).json()["current"]["scenes"][0]["scene_id"]
    change = [{"op": "update", "scene_id": stored_id, "patch": {"duration_seconds": 5, "effect": "monochrome"}}]
    diff = preview(client, other, project["id"], 1, change).json()
    assert diff["production"]["language"] == "ru"
    result = confirm(client, other, project["id"], diff, change)
    assert (result.status_code, result.json()["version"]) == (201, 2)
    assert result.json()["preview"]["order_after"] == [stored_id]


def test_narration_change_previews_without_a_paid_job_and_requires_admission(episode, monkeypatch):
    client, tenant, _, project, _, _, _ = episode
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    monkeypatch.setattr(studio, "capabilities", lambda: {"speech_enabled": True, "autopilot_enabled": True,
                                                       "video_generation_enabled": True})
    changes = [{"op": "update", "scene_id": "demo", "patch": {"narration_text": "New voiceover"}}]
    diff = preview(client, tenant, project, 1, changes).json()
    assert diff["production"]["narration_enabled"] is True
    assert diff["changes"][0]["after"]["speech_asset_id"] is None
    assert_counts(project, 1, 1)
    denied = confirm(client, tenant, project, diff, changes)
    assert (denied.status_code, denied.json()["code"]) == (402, "VIDEO_BUDGET_NOT_AUTHORIZED")
    assert_counts(project, 1, 1)
