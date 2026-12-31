"""Both catalogue profiles drive the existing scheduled preparation pipeline."""
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import json
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from postbridge.agent.tools import fingerprint_text, upsert_content_embedding
from postbridge.api import agent_internal
from postbridge.domain.errors import ValidationError as MaterialValidationError
from postbridge.integrations.material_catalog import CatalogError, CatalogueScope
from postbridge.models.domain import (
    AgentRunOrm, ChannelOrm, ContentItemOrm, MaterialSelectionOrm, MediaAssetOrm, PublicationTargetOrm, VideoAgentExecutionOrm,
    VideoProductionJobOrm,
)
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.services import material_selections as materials, ready_release_buffer as buffer
from postbridge.services import video_autopilot, video_media
from postbridge.services.video_auto_publication import execution_revisions, prepare_auto_posts, schedule_bridges
from postbridge.workers import video_batch_tasks, video_schedule_tasks, video_tasks
from tests.test_autonomous_topic_novelty import active_embedding_index, create_candidate  # noqa: F401
from tests.test_material_selections import Catalogue, selector, task, video_config
from tests.test_ready_release_runtime import _cycle, _run_video
from tests.test_video_autopilot import auto  # noqa: F401
from tests.test_video_bridges import video_bridge
from tests.test_video_post_drafts import ready  # noqa: F401
from tests.test_video_publication import publication  # noqa: F401
from tests.test_video_speech import speech  # noqa: F401
from tests.test_video_studio import state  # noqa: F401


OBJECT_RULES = dict(material_type="catalogued_object", group_by="object", date_policy="catalogue_text",
                    place_policy="optional", repeat_policy="object")


class OpenCollections:
    def __init__(self):
        self.requests = []
        self.downloads = []
        self.photos = Catalogue({"garden": (1901, "Paris"), "station": (1904, "Paris")})

    def json(self, url, params=None):
        self.requests.append((url, params))
        if url.endswith("/v1.1/search"):
            assert params["q"] == "sculpture" and "departmentId" not in params
            return {"objectIDs": [101]}
        if url.endswith("/v1/objects/101"):
            return {"objectID": 101, "title": "Small horse", "objectName": "Figurine", "medium": "Bronze",
                "objectURL": "https://www.metmuseum.org/art/collection/search/101", "objectDate": "ca. 330–320 BCE",
                "objectBeginDate": -330, "objectEndDate": -320, "isPublicDomain": True,
                "primaryImageSmall": "https://images.metmuseum.org/CRDImages/gr/fixture.jpg"}
        pytest.fail(f"Unexpected catalogue call: {url}")

    def image(self, url):
        self.downloads.append(url)
        return self.photos.download(SimpleNamespace(reference=url))

    def open(self, name, scope, deadline):
        if name == "the_met" and scope.material_type == "archival_photo":
            return nullcontext(self.photos)
        return nullcontext(materials.CATALOGUES[name](self, scope))


@pytest.mark.parametrize("profile", ["archival", "object"], ids=["archival-two-localized-editions", "legacy-met"])
def test_rules_on_normal_replenishment_and_video_admission(speech, publication, monkeypatch, profile):
    db, tenant, _, _, channels = publication
    factory = video_tasks.SESSION_LOCAL
    monkeypatch.setattr(video_batch_tasks, "SESSION_LOCAL", factory)
    monkeypatch.setattr(video_schedule_tasks, "SESSION_LOCAL", factory)
    collections = OpenCollections()
    monkeypatch.setattr(materials, "open_catalogue", collections.open)
    first, second = [video_bridge(db, tenant, channel) for channel in channels]
    second.source_channel_id = first.source_channel_id
    db.commit()
    bridges = schedule_bridges(db, tenant, first.source_channel_id)["items"]
    signatures = {"ru": "Из городского архива", "en": "From the city archive"}
    approval = {"confirmed": True, "caption": "Catalogue edition", "bridge_ids": [first.id, second.id],
                "copy": {"signature_by_language": signatures, "description_suffix_by_language": signatures},
        "expected_bridges": {b["id"]: b["settings_hash"] for b in bridges},
        "language_bridge_ids": {"ru": [first.id], "en": [second.id]}}
    if profile == "object":
        source = task(db, tenant, first.source_channel_id, config={"materials": {"request_key": str(uuid4()),
            "source": {"providers": ["the_met"], "queries": ["sculpture"], "rules": OBJECT_RULES}}})
        probes = [{"source_id": "the_met", "query": "sculpture"}]
        expected_dates = ["ca. 330–320 BCE"]
    else:
        source = selector(db, tenant, first.source_channel_id, provider="the_met",
                          queries=["garden", "station"], place="Paris")
        config = json.loads(source.task_config_json)
        policy = config["materials"]["source"]
        policy["provider"] = policy.pop("providers")[0]
        source.task_config_json = json.dumps(config)
        assert materials._policy_revision(policy) == materials._policy_revision({**policy,
            "rules": materials.LEGACY_RULES.model_dump()})
        probes = [{"source_id": "the_met", "query": query} for query in ("garden", "station")]
        expected_dates = ["1901", "1904"]
    schedule = task(db, tenant, first.source_channel_id, mode="video_autopilot", cron="*/15 * * * *",
        config=video_config(source, language="ru", narration=True, variants=[{"language": "en", "voice": "Charon"}],
                            auto_publication=approval, production_lead_minutes=5))
    instant = datetime.now(UTC).replace(second=0, microsecond=0)
    # Refill owns this test window. The independent source stays outside it.
    source.next_run_at = instant + timedelta(days=1)
    schedule.next_run_at = instant + timedelta(minutes=2)
    schedule_id = schedule.id
    buffer.configure_by_owner(db, tenant, schedule_id, "actor",
        buffer.ReadyBufferSettings(horizon=2, max_attempts=2, sources=probes))
    db.commit()

    gateway = video_autopilot.gateway_json

    def fake_gateway(path, body, correlation):
        assert profile == "archival", "The retired input must never reach generation"
        if path.endswith("/completions"):
            ctx = json.loads(body["messages"][-1]["content"])
            order = ctx.get("required_asset_order")
            if order:
                year = ctx["materials"][0]["year"]
                scene_copy = [{"asset_id": asset, "duration_seconds": 12 / len(order), "caption": "Париж",
                               "narration_text": "Париж на архивном снимке."} for asset in order]
                copy = {"title": f"Париж, {year}", "description": f"История Парижа. {year}."}
            else:
                year = ctx["publication"]["title"].rsplit(" ", 1)[-1]
                scene_copy = [{"caption": "Paris", "narration_text": "Paris in a historic photograph."}
                              for _ in ctx["scenes"]]
                copy = {"title": f"Paris, {year}", "description": f"History of Paris. {year}."}
            plan = {"scenes": scene_copy, "publication": copy}
            return {"usage": {"total_tokens": 7}, "choices": [{"message": {"content": json.dumps(plan)}}]}
        assert path == "/v1/bounded/audio/generations"
        return gateway(path, body, correlation)

    commands = []
    ffmpeg = video_media._ffmpeg

    def capture_subtitles(args):
        commands.extend(arg for arg in args if "subtitle-" in arg and "drawtext=" in arg)
        return ffmpeg(args)

    monkeypatch.setattr(video_autopilot, "gateway_json", fake_gateway)
    monkeypatch.setattr(video_media, "_ffmpeg", capture_subtitles)
    selection_ids = set()
    for episode, date in enumerate(expected_dates):
        if episode:
            instant += timedelta(minutes=5)
        _cycle(factory, tenant, schedule_id, instant)
        _cycle(factory, tenant, schedule_id, instant)
        db.expire_all()
        status = buffer.status(db, tenant, schedule_id)
        assert status["issues_ready"] == episode, status["last_shortage"]
        release = db.scalar(select(ReadyReleaseOrm).where(
            ReadyReleaseOrm.task_id == schedule_id, ReadyReleaseOrm.status == "preparing"))
        assert release, status["last_shortage"]
        run_id = release.issue["production_receipt"]["run_id"]
        execution = db.get(VideoAgentExecutionOrm, run_id)
        bundle = execution.input_snapshot["material_selection"]
        assert bundle["edition_key"] not in selection_ids
        selection_ids.add(bundle["edition_key"])
        if profile == "object":
            subject = bundle["subject"]
            assert subject["id"] == "the_met:101"
            assert subject["date"] == {"text": date, "start_year": -330, "end_year": -320, "precision": "approximate"}
            assert all(frame["subject_id"] == subject["id"] and frame["rights_evidence"] for frame in bundle["frames"])
            assert "verified_materials" not in bundle
            job_count = select(func.count()).select_from(VideoProductionJobOrm).where(VideoProductionJobOrm.tenant_id == tenant)
            jobs_before = db.scalar(job_count)
            video_schedule_tasks.prepare_video_agent_run.run(run_id)
            db.expire_all()
            run = db.get(AgentRunOrm, run_id)
            assert (run.status, run.error_code) == ("failed", "VIDEO_MATERIAL_REVIEW_REQUIRED")
            assert execution.batch_id is None and execution.project_id is None
            assert db.scalar(job_count) == jobs_before
            assert db.scalar(select(func.count()).select_from(PublicationTargetOrm)) == 0
            assert len(collections.downloads) == 1
            return
        assert bundle["year"] == int(date) and bundle["place"] == "Paris" and "subject" not in bundle
        subtitle_count = len(commands)
        _run_video(factory, tenant, run_id)
        db.expire_all()
        revisions = execution_revisions(db, execution)
        assert len(revisions) == 2
        for revision in revisions:
            job = db.scalar(select(VideoProductionJobOrm).where(VideoProductionJobOrm.revision_id == revision.id))
            assert job.progress_json["material_selection"] == bundle
            assert db.get(MediaAssetOrm, job.output_asset_id).content_type == "video/mp4"
            assert {scene["asset_id"] for scene in job.progress_json["scenes"]} == {f["asset_id"] for f in bundle["frames"]}
            assert all(scene["speech_asset_id"] and scene["narration_text"] for scene in job.progress_json["scenes"])
        assert len(commands) >= subtitle_count + 2
        posts = prepare_auto_posts(db, tenant, run_id)["items"]
        assert prepare_auto_posts(db, tenant, run_id)["items"] == posts
        db.commit()
        contents = [db.get(ContentItemOrm, post["content_item_id"]) for post in posts]
        assert {content.language for content in contents} == {"ru", "en"}
        for content in contents:
            assert date in content.body_markdown
            assert "Postbridge" not in content.body_markdown
            assert content.body_markdown.count(signatures[content.language]) == 1
            assert all(
                all(frame[key] in content.body_markdown for key in ("creator", "credit", "license", "record_url"))
                for frame in bundle["frames"]
            )
        if episode == 0:
            # Seed the existing index with a different second topic and the current first drafts.
            create_candidate(db, source, "Station 1", status="proposed", model="active-index", vector=[0.0, 1.0])
            for content in contents:
                upsert_content_embedding(db, tenant_id=tenant, channel_id=source.channel_id, entity_type="content_item",
                    entity_id=content.id, model_name="active-index", vector=[1.0, 0.0],
                    text_hash=fingerprint_text(f"{content.title}\n{content.body_markdown}"))
            db.commit()

    instant += timedelta(minutes=5)
    _cycle(factory, tenant, schedule_id, instant)
    _cycle(factory, tenant, schedule_id, instant)
    db.expire_all()
    assert buffer.status(db, tenant, schedule_id)["issues_ready"] == 2
    assert db.scalar(select(func.count()).select_from(AgentRunOrm).where(AgentRunOrm.agent_task_id == schedule_id)) == 2
    assert db.scalar(select(func.count()).select_from(PublicationTargetOrm)) == 0
    assert collections.photos.queries == ["garden", "garden", "station"]


def test_stale_material_review_returns_conflict():
    from postbridge.api.main import _status_code_for_error

    assert _status_code_for_error(materials.material_error("MATERIAL_SCHEDULE_CHANGED", "Fixture")) == 409


def test_rules_reject_partial_or_mixed_profiles_and_incompatible_sources():
    base = {"providers": ["the_met"], "queries": ["sculpture"]}
    for rules in ({}, {"material_type": "archival_photo"}, {**OBJECT_RULES, "group_by": "place_year"}):
        with pytest.raises(ValidationError):
            materials.SelectionPolicy.model_validate({**base, "rules": rules})
    assert not materials.supports_material_type("wikimedia_commons", "catalogued_object")
    assert materials.supports_material_type("wikimedia_commons", "archival_photo")
    assert materials.supports_material_type("the_met", "catalogued_object")


def test_retired_builtin_cleveland_cannot_search_and_keeps_saved_history(state, monkeypatch):
    from importlib.util import find_spec

    db, tenant, _, material, _ = state
    assert find_spec("postbridge.integrations.cleveland_materials") is None
    catalogues = agent_internal.list_material_catalogues(tenant)["items"]
    assert {item["id"] for item in catalogues} == {"the_met", "wikimedia_commons"}
    with pytest.raises(CatalogError) as unavailable:
        with materials.open_catalogue("cleveland_art", CatalogueScope(), 0):
            pytest.fail("A removed catalogue cannot open")
    assert unavailable.value.code == "MATERIAL_CATALOG_UNAVAILABLE"
    channel = ChannelOrm(id=str(uuid4()), tenant_id=tenant, platform="postbridge",
                         kind="source", title="Fixture", status="connected")
    db.add(channel)
    db.commit()

    source = {"providers": ["cleveland_art"], "queries": ["sculpture"], "rules": OBJECT_RULES}
    config = {"materials": {"request_key": "retired-source-history", "source": source}}
    with pytest.raises(MaterialValidationError) as rejected:
        task(db, tenant, channel.id, config=config)
    assert rejected.value.code == "MATERIAL_SCHEDULE_INVALID"
    # Simulate a pre-existing source and a completed selection already visible to its owner.
    saved = task(db, tenant, channel.id, config={"materials": {
        **config["materials"], "source": {**source, "providers": ["the_met"]},
    }})
    saved.task_config_json = json.dumps(config)
    past = materials.enqueue(db, saved.id, tenant, occurrence_key="before-retirement")
    past.status = "completed"
    snapshot = {"version": past.id, "provider": "cleveland_art", "subject": {"id": "cleveland_art:102"},
                "frames": [{"asset_id": material["media_asset_id"], "credit": "Fixture archive"}]}
    past.trace_json = json.dumps({"result": {"material_selection": snapshot}})
    db.add(MaterialSelectionOrm(id=past.id, tenant_id=tenant, source_task_id=saved.id,
                                edition_key="historical-edition", snapshot=snapshot))
    db.commit()

    monkeypatch.setattr(materials, "open_catalogue", lambda *_: pytest.fail("Retired provider must never open"))
    current = materials.enqueue(db, saved.id, tenant, occurrence_key="after-retirement")
    db.commit()
    materials.process(db, current.id)
    db.refresh(current)
    assert (current.status, current.error_code) == ("failed", "MATERIAL_CATALOG_UNAVAILABLE")
    assert agent_internal.get_service_agent_run(past.id, tenant, db)["result"]["material_selection"] == snapshot
    assert db.get(MaterialSelectionOrm, past.id).snapshot == snapshot
    assert db.scalar(select(func.count()).select_from(MaterialSelectionOrm)) == 1
