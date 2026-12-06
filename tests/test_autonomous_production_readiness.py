"""Preflight checks prevent buffered video and editorial spending on blocked releases."""
from datetime import UTC, datetime, timedelta
import json

import pytest
from sqlalchemy import select

from postbridge.db import SESSION_LOCAL
from postbridge.domain.errors import ValidationError
from postbridge.models.domain import (
    AgentRunOrm, AgentTaskOrm, BridgeOrm, ChannelCredentialOrm, MediaAssetOrm, MediaGenerationJobOrm,
    VideoAgentExecutionOrm, VideoProjectOrm,
)
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.services import editorial_image_billing, material_selections, ready_release_buffer as buffer
from postbridge.services import ready_release_checks as checks
from postbridge.services.ready_release_refill import run_cycle
from postbridge.workers import media_generation_tasks, video_schedule_tasks
from tests.test_autonomous_topic_novelty import configure, configure_video, install_catalogue, new_source
from tests.test_editorial_media_autopublish import _editorial
from tests.test_ready_release_buffer import ready_database  # noqa: F401


def _shortage(db, tenant, task, stage, code):
    shortage = buffer.status(db, tenant, task)["last_shortage"]
    assert (shortage["stage"], shortage["code"]) == (stage, code)


def test_video_rechecks_destination_then_honors_the_authoritative_budget_gate(ready_database, monkeypatch):
    tenant, task_id, *_ = _editorial("max")
    subject = "carriages deliver letters along the coast"
    provider = "readiness-video"
    catalogue = install_catalogue(monkeypatch, provider, {subject: (1910, "Paris")})
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        source = new_source(db, tenant, task.channel_id, provider, [subject], "Paris")
        configure_video(db, task, source)
        config = json.loads(task.task_config_json)
        config["variants"] = []
        task.task_config_json = json.dumps(config)
        bridge = db.scalar(select(BridgeOrm).where(BridgeOrm.source_channel_id == task.channel_id))
        credential = db.scalar(select(ChannelCredentialOrm).where(ChannelCredentialOrm.channel_id == bridge.target_channel_id))
        credential.status = "revoked"
        db.flush()
        configure(db, task, source, provider, [subject])
        start = datetime.now(UTC)
        for minutes in (0, 2):
            run_cycle(db, task_id, tenant, now=start + timedelta(minutes=minutes))
            _shortage(db, tenant, task_id, "approval", "VIDEO_DESTINATION_UNAVAILABLE")
        assert catalogue.queries == []
        assert not db.scalars(select(VideoAgentExecutionOrm)).all()

        credential.status = "active"
        db.commit()
        run_cycle(db, task_id, tenant, now=start + timedelta(minutes=4))
        execution, = db.scalars(select(VideoAgentExecutionOrm)).all()
        run_id = execution.id
        assert db.get(AgentRunOrm, run_id).status == "queued"

    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    monkeypatch.setattr(material_selections, "_assert_actor", lambda task: None)
    calls = []

    def denied(path, value):
        calls.append((path, value.id))
        raise ValidationError(code="BILLING_USAGE_AI_CONTENT_GITSELL_TOKENS_MONTHLY_LIMIT",
                              message="The workspace reached the monthly budget")

    def unexpected_project(*args, **kwargs):
        pytest.fail("A budget failure cannot reach project production")

    monkeypatch.setattr(video_schedule_tasks, "callback", denied)
    monkeypatch.setattr(video_schedule_tasks, "create_project", unexpected_project)
    video_schedule_tasks.prepare_video_agent_run.run(run_id)
    video_schedule_tasks.prepare_video_agent_run.run(run_id)
    with SESSION_LOCAL() as db:
        run_cycle(db, task_id, tenant, now=start + timedelta(minutes=6))
        _shortage(db, tenant, task_id, "budget", "BILLING_USAGE_AI_CONTENT_GITSELL_TOKENS_MONTHLY_LIMIT")
        assert not db.scalars(select(VideoProjectOrm)).all()
    assert calls == [("reserve-agent-run", run_id)]


def test_editorial_retains_verified_release_while_media_or_format_is_blocked(ready_database, monkeypatch):
    tenant, task_id, *_ = _editorial("max")
    subject = "printmakers arrange portraits at outdoor fair"
    provider = "readiness-editor"
    catalogue = install_catalogue(monkeypatch, provider, {subject: (1928, "Lisbon")})
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        task.content_item_id = None
        source = new_source(db, tenant, task.channel_id, provider, [subject], "Lisbon", editorial=True)
        configure(db, task, source, provider, [subject])
        result, _ = material_selections.verify_for_buffer(db, tenant, source.id,
            [buffer.SourceProbe(source_id=provider, query=subject)], consumer_id=task_id,
            used_selection_ids=set(), image_only=True)
        probe, material = result
        asset_ids = [frame["asset_id"] for frame in material["frames"]]
        release_id, = buffer.refill(db, tenant, task_id, lambda key: [
            buffer.VerifiedMaterials(asset_ids=asset_ids, evidence_id=material["version"],
                                     fingerprint=material["edition_key"])] if key == probe else [])
        asset = db.get(MediaAssetOrm, asset_ids[0])
        original_type = asset.content_type
        db.commit()
        clock = datetime.now(UTC)

        original_available = checks.stored_asset_available
        with monkeypatch.context() as storage:
            storage.setattr(checks, "stored_asset_available", lambda value: False)
            for minutes in (0, 2):
                run_cycle(db, task_id, tenant, now=clock + timedelta(minutes=minutes))
                _shortage(db, tenant, task_id, "materials", "READY_BUFFER_MATERIALS_UNAVAILABLE")
                assert db.get(ReadyReleaseOrm, release_id).issue is None
        assert checks.stored_asset_available is original_available
        asset.content_type = "image/webp"
        db.commit()
        run_cycle(db, task_id, tenant, now=clock + timedelta(minutes=4))
        _shortage(db, tenant, task_id, "format", "READY_BUFFER_INPUT_FORMAT_UNSUPPORTED")
        assert db.get(ReadyReleaseOrm, release_id).issue is None
        assert not db.scalars(select(MediaGenerationJobOrm)).all()

        asset.content_type = original_type
        db.commit()
        run_cycle(db, task_id, tenant, now=clock + timedelta(minutes=6))
        run_cycle(db, task_id, tenant, now=clock + timedelta(minutes=8))
        release, = db.scalars(select(ReadyReleaseOrm).where(ReadyReleaseOrm.task_id == task_id)).all()
        assert release.id == release_id and release.status == "ready"
        assert release.issue["snapshot"]["kind"] == "editorial" and len(catalogue.downloads) == 1
        assert buffer.status(db, tenant, task_id)["last_shortage"] is None


def test_queued_editorial_image_rechecks_revoked_actor_before_budget_and_provider(ready_database, monkeypatch):
    tenant, task_id, *_ = _editorial("max")
    subject = "early electric lights illuminate market lanes"
    provider = "readiness-paid-editor"
    install_catalogue(monkeypatch, provider, {subject: (1915, "Lisbon")})
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    monkeypatch.setenv("SAAS_BASE_URL", "https://saas.fixture.test")
    monkeypatch.setenv("STATUS_EVENT_WEBHOOK_TOKEN", "test-token")
    access = {"allowed": True}

    def assert_actor(task):
        if not access["allowed"]:
            raise ValidationError(code="MATERIAL_ACTOR_REVOKED", message="Workspace access has changed")

    def unexpected(*args, **kwargs):
        pytest.fail("A revoked schedule must not reach budget admission or image generation")

    monkeypatch.setattr(material_selections, "_assert_actor", assert_actor)
    monkeypatch.setattr(editorial_image_billing, "authorize", unexpected)
    monkeypatch.setattr(media_generation_tasks, "generate_image_bytes", unexpected)
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        task.content_item_id = None
        source = new_source(db, tenant, task.channel_id, provider, [subject], "Lisbon", editorial=True)
        configure(db, task, source, provider, [subject], image=True)
        start = datetime.now(UTC)
        run_cycle(db, task_id, tenant, now=start)
        job, = db.scalars(select(MediaGenerationJobOrm)).all()
        job_id = job.id
        assert job.status == "pending"

    access["allowed"] = False
    assert media_generation_tasks.process_media_generation_job_task.run(job_id)["status"] == "failed"
    assert media_generation_tasks.process_media_generation_job_task.run(job_id)["status"] == "failed"
    with SESSION_LOCAL() as db:
        run_cycle(db, task_id, tenant, now=start + timedelta(minutes=2))
        _shortage(db, tenant, task_id, "approval", "EDITORIAL_MEDIA_CONSENT_REQUIRED")
        job = db.get(MediaGenerationJobOrm, job_id)
        assert job.error_code == "EDITORIAL_MEDIA_CONSENT_REQUIRED" and job.usage_tokens_charged is None
        assert len(db.scalars(select(MediaGenerationJobOrm)).all()) == 1
