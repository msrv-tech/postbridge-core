"""One picker and one evidence-copy path for different reviewed material sources."""

from copy import deepcopy

import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select

from postbridge.db import SESSION_LOCAL
from postbridge.domain.errors import ValidationError
from postbridge.integrations import material_mcp as wire
from postbridge.models.domain import AgentRunOrm, ContentItemOrm, MaterialSelectionOrm, MaterialSelectionUseOrm, MediaAssetOrm
from postbridge.models.ready_release import ReadyReleaseBufferOrm, ReadyReleaseOrm
from postbridge.services import material_selections as materials, ready_release_buffer as buffer, ready_release_refill
from postbridge.services.video_auto_publication import schedule_bridges
from postbridge.services.video_studio import VideoCreate, create_project, get_project
from postbridge.workers import ready_release_tasks, video_tasks
from tests.test_material_mcp_scheduling import Bridge, EXAMPLES, _queued, _source, hosted, ordinary, ready_database  # noqa: F401
from tests.test_material_selections import task, video_config
from tests.test_video_bridges import video_bridge
from tests.test_video_post_drafts import ready  # noqa: F401
from tests.test_video_publication import publication  # noqa: F401
from tests.test_video_autopilot import auto  # noqa: F401
from tests.test_video_speech import speech, variant  # noqa: F401
from tests.test_video_studio import state  # noqa: F401

GROUP_RULES = {"version": "material_rules.v2", "required_facts": ["date.year", "place.label"],
    "date_precision": ["exact"], "group_by": ["place.label", "date.year"],
    "repeat_key": ["episode.theme", "place.label", "date.year"]}
RECORD_RULES = {"version": "material_rules.v2", "required_facts": ["record.identity", "title", "object_type", "date.text"],
    "date_precision": ["exact", "range", "approximate", "stated"], "group_by": ["record.identity"],
    "repeat_key": ["record.identity"]}
COMMON_FIELDS = ["record.identity", "title", "creator", "object_type", "date.text"]


def _configuration(profile, **changes):
    example = EXAMPLES[f"synthetic-{profile}"]
    source_id = example["readback"]["source_id"]
    descriptor = deepcopy(example["context_response"]["source_descriptor"])
    cluster = profile == "archive"
    rules = GROUP_RULES if cluster else RECORD_RULES
    descriptor["verified_fact_fields"] = COMMON_FIELDS + (["date.year", "place.label"] if cluster else [])
    return source_id, {"providers": [source_id], "mcp_sources": {source_id: descriptor}, "rules": rules,
        "queries": ["published holdings"], "min_frames": 2 if cluster else 1, "max_frames": 2 if cluster else 1,
        **({"year_from": 1900, "year_to": 1940} if cluster else {}), **changes}


def _task(db, tenant, channel, profile):
    _, source = _configuration(profile)
    return task(db, tenant, channel, config={"materials": {"request_key": str(uuid4()), "source": source}})


class VerifiedBridge(Bridge):
    def exchange(self, request):
        body = json.loads(request.content)
        if "stock_source" in body:
            assert request.url.path.endswith("/authorize-material-run")
            return httpx.Response(200, json={"authorized": True, "source_authorized": True}) if (
                body["actor_id"] not in self.revoked and not self.bad_rights) else httpx.Response(403)
        return super().exchange(request)

    def alternate_records(self, source_id, *, replace_first=False):
        first = self.example["search_result"]["candidates"][0]
        if replace_first:
            first["record_id"] = "different-archival-entry"
            first["record_url"] += "-new"
            first["record_ref"] = wire._ref("material-record.v2", source_id, first["record_id"])
        alternate = deepcopy(first)
        alternate["record_id"] += "-2"
        alternate["record_url"] += "-2"
        alternate["record_ref"] = wire._ref("material-record.v2", source_id, alternate["record_id"])
        first["files"] = first["files"][:1]
        first["files"][0]["asset_ref"] = uuid4().hex
        first["files"][0]["file_ref"] = wire._ref("material-file.v2", source_id, first["record_id"], first["files"][0]["file_id"])
        alternate["files"] = alternate["files"][:1]
        alternate["files"][0]["asset_ref"] = uuid4().hex
        alternate["files"][0]["file_ref"] = wire._ref("material-file.v2", source_id, alternate["record_id"], alternate["files"][0]["file_id"])
        self.example["search_result"]["candidates"] = [first, alternate]


@pytest.mark.parametrize(("profile", "date", "count"), [("archive", "1936", 2), ("objects", "ca. 1880–1895", 1)])
def test_verified_rules_scheduled_probe_and_two_drafts(ordinary, monkeypatch, profile, date, count):
    db, tenant, _, channel = ordinary
    source = _task(db, tenant, channel, profile)
    bridge = VerifiedBridge(monkeypatch, SESSION_LOCAL, profile)
    if count == 2:
        bridge.alternate_records(_configuration(profile)[0])
    run_id = _queued(db, source)
    materials.process(db, run_id)
    materials.process(db, run_id)
    db.expire_all()
    run = db.get(AgentRunOrm, run_id)
    assert (run.status, run.error_code) == ("completed", None)
    selected = db.get(MaterialSelectionOrm, run_id).snapshot
    assert "subject" not in selected
    proof = selected["verified_materials"]
    assert proof["version"] == "verified_materials.v2"
    assert len({frame["record_url"] for frame in selected["frames"]}) == count
    assert [entry["asset_id"] for entry in proof["frame_facts"]] == [frame["asset_id"] for frame in selected["frames"]]
    assert all(entry["facts"]["date.text"] == date for entry in proof["frame_facts"])
    assert [body["op"] for _, body, _ in bridge.probes] == ["search", *(["asset"] * count)]
    assert len({identifier for identifier, _, _ in bridge.probes}) == 1

    for language, heading in (("ru", "Источники"), ("en", "Sources")):
        draft = task(db, tenant, channel, config={"materials": {"request_key": str(uuid4()),
            "draft": {"source_task_id": source.id, "language": language}}})
        draft_run_id = _queued(db, draft)
        materials.process(db, draft_run_id)
        db.expire_all()
        draft_run = db.get(AgentRunOrm, draft_run_id)
        assert draft_run.status == "awaiting_review"
        item = db.get(ContentItemOrm, draft_run.content_item_id)
        assert item.language == language
        assert item.title == selected["frames"][0]["title"]
        body = item.body_markdown
        assert date in body and heading in body and "Made with Postbridge" not in body
        for frame in selected["frames"]:
            assert frame["record_url"] in body and frame["credit"] in body and frame["license"] in body
    replay = db.get(AgentRunOrm, run_id)
    assert replay.status == "completed" and len(bridge.probes) == count + 1


@pytest.mark.parametrize("block", ["rights", "revocation", "replay_revocation"])
def test_source_rights_and_revocation_fail_closed(ordinary, monkeypatch, block):
    db, tenant, _, channel = ordinary
    source = _task(db, tenant, channel, "objects")
    bridge = VerifiedBridge(monkeypatch, SESSION_LOCAL, "objects")
    bridge.bad_rights = block == "rights"

    def revoke(_, body, __):
        if block == "revocation" and body["op"] == "asset":
            bridge.revoked.add("actor")

    bridge.after_readback = revoke
    run_id = _queued(db, source)
    materials.process(db, run_id)
    db.expire_all()
    if block == "replay_revocation":
        bridge.bad_rights = True
        draft = task(db, tenant, channel, config={"materials": {"request_key": str(uuid4()),
            "draft": {"source_task_id": source.id, "language": "en"}}})
        rejected = db.get(AgentRunOrm, _queued(db, draft))
        assert rejected.error_code == "MATERIAL_ACTOR_REVOKED"
        assert db.scalar(select(func.count()).select_from(MaterialSelectionUseOrm)) == 0
    else:
        failed = db.get(AgentRunOrm, run_id)
        assert failed.status == "failed"
        assert failed.error_code in {"MATERIAL_ACTOR_REVOKED", "MATERIAL_IMAGE_RIGHTS_UNVERIFIED",
                                     "MATERIAL_NO_VERIFIED_SELECTION"}
        assert db.scalar(select(func.count()).select_from(MaterialSelectionOrm)) == 0
        assert db.scalar(select(func.count()).select_from(MediaAssetOrm)) == 0


def test_source_edit_keeps_completed_receipt_and_blocks_legacy_edition(ordinary, monkeypatch):
    db, tenant, _, channel = ordinary
    source, source_id = _source(db, tenant, channel, "archive")
    bridge = VerifiedBridge(monkeypatch, SESSION_LOCAL, "archive")
    old_run = _queued(db, source)
    materials.process(db, old_run)
    db.expire_all()
    original = deepcopy(db.get(MaterialSelectionOrm, old_run).snapshot)
    _, config = _configuration("archive")
    request = json.loads(source.task_config_json)["materials"]["request_key"]
    candidate = materials.save_task(db, tenant_id=tenant, channel_id=channel, goal_text=source.goal_text,
        editorial_instructions=None, schedule_cron=source.schedule_cron, timezone=source.timezone, created_by="actor",
        mode="topic_scout", autonomy_mode="draft_approval", content_item_id=None, config={
            "request_key": request, "source": config, "replace_task_id": source.id,
            "expected_hash": materials.task_hash(source)})
    assert candidate.id == source.id
    db.commit()

    bridge.alternate_records(source_id, replace_first=True)
    bridge.probes.clear()
    run_id = _queued(db, candidate)
    materials.process(db, run_id)
    db.expire_all()
    assert [body["op"] for _, body, _ in bridge.probes] == ["search"]
    attempts = json.loads(db.get(AgentRunOrm, run_id).trace_json)["result"]["catalogue_attempts"]
    assert attempts[0]["status"] == "topic_repeat"
    assert db.get(MaterialSelectionOrm, old_run).snapshot == original
    assert db.scalar(select(func.count()).select_from(MaterialSelectionOrm)) == 1


def test_incompatible_source_is_rejected_during_schedule_save(ordinary):
    db, tenant, _, channel = ordinary
    identifier, config = _configuration("archive")
    config["mcp_sources"][identifier]["verified_fact_fields"].remove("date.year")
    with pytest.raises(ValidationError) as failed:
        task(db, tenant, channel, config={"materials": {"request_key": str(uuid4()), "source": config}})
    assert failed.value.code == "MATERIAL_SCHEDULE_INVALID"


@pytest.mark.parametrize(("profile", "date", "duration", "scene_count"), [
    ("objects", "ca. 1880–1895", 10, 1),
    ("objects", "ca. 1880–1895", 20, 5),
    ("archive", "1936", 20, 5),
])
def test_verified_video_preserves_approved_frames_and_facts_in_both_locales(speech, profile, date, duration, scene_count):
    from hashlib import sha256
    import subprocess
    from postbridge.models.domain import VideoProductionJobOrm
    from postbridge.services.video_studio import store_video_material

    db, tenant, _, material, directory, calls = speech
    identifier, config = _configuration(profile)
    fixture = EXAMPLES[f"synthetic-{profile}"]["search_result"]["candidates"][0]
    record, _ = next(wire._candidate_records(identifier, fixture,
        materials.CatalogueScope(material_type="verified"), pytest.fail))
    assets = [material["media_asset_id"]]
    records = [record]
    if profile == "archive":
        second = directory / "annex.png"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=240x240",
                        "-frames:v", "1", "-threads", "1", str(second)], check=True, timeout=30)
        assets.append(store_video_material(db, tenant, second)["media_asset_id"])
        records.append(record.model_copy(update={"record_url": f"{record.record_url}-annex", "title": "Additional archival view"}))
    frames, photos, originals = [], [], {}
    for asset_id, fact in zip(assets, records, strict=True):
        asset = db.get(MediaAssetOrm, asset_id)
        path = directory / "storage" / asset.object_key
        resource = path.read_bytes()
        originals[path] = resource
        digest = sha256(resource).hexdigest()
        frames.append({"asset_id": asset_id, "sha256": digest, "rights_evidence": fact.rights_evidence,
                       "record_url": fact.record_url, "credit": fact.credit, "creator": fact.creator, "license": fact.license})
        photos.append((fact, resource, asset.content_type, digest))
    payload = materials.verified_materials.snapshot_data(materials.SelectionPolicy.model_validate(config).rules,
        frames, photos, "published holdings")
    selection = {"version": str(uuid4()), "source_task_id": str(uuid4()), "edition_key": "fixture",
                 "topic": record.title, "frames": frames, "verified_materials": payload}

    create = VideoCreate(brief="Explain the verified record", request_key=str(uuid4()), mode="autopilot", language="ru",
        duration_seconds=duration, storyboard_scene_count=scene_count, narration_enabled=True,
        scenes=[{"asset_id": asset} for asset in assets])
    project = create_project(db, tenant, create, material_selection=selection)
    video_tasks.process_video_job.run(project["current"]["job_id"])
    db.expire_all()
    original = get_project(db, tenant, project["id"])
    english, _ = variant(speech, original, language="en")
    for language, localized_label, result in (("ru", "Дата по источнику", original["current"]),
                                              ("en", "Date as recorded", english["current"])):
        assert result["status"] == "succeeded", result
        assert result["language"] == language
        assert result["output_duration_seconds"] == pytest.approx(duration, abs=0.15)
        assert [scene["asset_id"] for scene in result["scenes"]] == [assets[index % len(assets)]
                                                                 for index in range(scene_count)]
        assert db.get(VideoProductionJobOrm, result["job_id"]).progress_json["material_selection"] == selection
        caption = materials.publication_caption(selection, language, result["publication"]["description"])
        assert localized_label in caption and date in caption and record.license in caption
        for frame in frames:
            assert frame["record_url"] in caption and frame["creator"] in caption
    assert all(path.read_bytes() == raw for path, raw in originals.items())
    assert calls and all(path.endswith("/bounded/audio/generations") for path, _ in calls)


def test_verified_ready_binding_checks_current_rights_and_asset_order(publication, hosted, monkeypatch):
    db, tenant, _, _, channels = publication
    for name in ("VIDEO_AI_ENABLED", "VIDEO_SPEECH_ENABLED"):
        monkeypatch.setenv(name, "1")
    monkeypatch.setenv("AI_GATEWAY_BASE_URL", "https://gateway.fixture.test")
    monkeypatch.setenv("AI_GATEWAY_DEFAULT_MODEL", "fixture-text")
    monkeypatch.setenv("AI_IMAGE_GENERATION_MODEL", "gemini-2.5-flash-image")
    factory = video_tasks.SESSION_LOCAL
    monkeypatch.setattr(ready_release_tasks, "SESSION_LOCAL", factory)
    first, second = [video_bridge(db, tenant, channel) for channel in channels]
    second.source_channel_id = first.source_channel_id
    db.commit()
    channel = first.source_channel_id
    source = _task(db, tenant, channel, "archive")
    source_id, _ = _configuration("archive")
    routes = schedule_bridges(db, tenant, channel)["items"]
    approval = {"confirmed": True, "caption": "Fixture archive", "bridge_ids": [first.id, second.id],
        "expected_bridges": {route["id"]: route["settings_hash"] for route in routes},
        "language_bridge_ids": {"ru": [first.id], "en": [second.id]}}
    schedule = task(db, tenant, channel, config=video_config(source, language="ru",
        variants=[{"language": "en", "voice": "Charon"}], auto_publication=approval,
        production_lead_minutes=5), mode="video_autopilot")
    task_id = schedule.id
    row = buffer.configure_by_owner(db, tenant, task_id, "actor", buffer.ReadyBufferSettings(
        horizon=1, max_attempts=1, sources=[{"source_id": source_id, "query": "published holdings"}]))
    db.commit()
    bridge = VerifiedBridge(monkeypatch, factory, "archive")
    bridge.alternate_records(source_id)
    deliveries = []
    monkeypatch.setattr(ready_release_tasks.refill_ready_buffer, "delay", lambda *args: deliveries.append(args))
    assert ready_release_tasks.dispatch_ready_buffers.run() == 1
    ready_release_tasks.refill_ready_buffer.run(*deliveries[0])
    ready_release_tasks.refill_ready_buffer.run(*deliveries[0])
    db.expire_all()

    row = db.get(ReadyReleaseBufferOrm, task_id)
    issue = db.scalar(select(ReadyReleaseOrm).where(ReadyReleaseOrm.task_id == task_id))
    assert row.material_refill["status"] == "closed"
    assert issue.status == "materials_ready"
    assert len(bridge.probes) == 3
    proof = ready_release_refill.material_snapshot(db, schedule, row, issue.material)
    assert proof["verified_materials"]["version"] == "verified_materials.v2"
    assert [frame["asset_id"] for frame in proof["frames"]] == issue.material["asset_ids"]
    assert ready_release_refill.material_snapshot(db, schedule, row, {
        **issue.material, "asset_ids": list(reversed(issue.material["asset_ids"]))}) is None
    bridge.bad_rights = True
    assert ready_release_refill.material_snapshot(db, schedule, row, issue.material) is None
    assert len(bridge.probes) == 3


def test_task_owner_is_scoped_to_private_material_source_readback(ordinary, monkeypatch):
    db, tenant, other, channel = ordinary
    source = _task(db, tenant, channel, "objects")
    draft = task(db, tenant, channel, config={"materials": {"request_key": str(uuid4()),
        "draft": {"source_task_id": source.id, "language": "en"}}})
    db.commit()
    bridge = VerifiedBridge(monkeypatch, SESSION_LOCAL, "objects")

    url = "/internal/service/agent/tasks"
    denied = bridge.client.get(url, headers={"X-Tenant-Id": tenant})
    assert denied.status_code in {401, 403}
    auth = {"Authorization": "Bearer fixture-service"}
    response = bridge.client.get(url, headers={**auth, "X-Tenant-Id": tenant})
    assert response.status_code == 200
    entries = {item["id"]: item for item in response.json()}
    assert entries[source.id]["material_owner_actor_id"] == source.created_by
    assert entries[source.id]["template_hash"] == materials.task_hash(source)
    assert "material_owner_actor_id" not in entries[draft.id]
    foreign = bridge.client.get(url, headers={**auth, "X-Tenant-Id": other})
    assert foreign.status_code == 200 and not foreign.json()
