"""Replenish and claim verified releases without performing provider sends."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from threading import Barrier
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from postbridge.api.main import app
from postbridge.db import Base, ENGINE, SESSION_LOCAL, init_db
from postbridge.domain.errors import ValidationError
from postbridge.domain.models import PostPayload
from postbridge.models.domain import (
    AgentRunOrm, AgentTaskOrm, BridgeOrm, ChannelCredentialOrm, ChannelOrm, ContentItemOrm, MediaAssetOrm,
    PublicationPlanOrm, PublicationTargetOrm, RenderVariantOrm, TenantOrm, VideoAgentExecutionOrm, VideoBatchItemOrm, VideoBatchOrm,
    VideoProductionJobOrm,
)
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.services import ready_release_buffer as buffer
from postbridge.services.editorial_media import schedule_ready_draft, verify_scheduled_target
from postbridge.services.publication_target_executor import _set_article_media
from postbridge.services.video_auto_publication import schedule_bridges
from postbridge.services.video_post_drafts import PrepareVideoPost, prepare_post_draft
from postbridge.services.video_schedules import enqueue_video_agent_run
from postbridge.services.video_studio import VideoCreate, create_project
from tests.test_editorial_media_autopublish import PNG, _editorial


@pytest.fixture
def ready_database(monkeypatch, tmp_path):
    monkeypatch.setenv("MEDIA_STORAGE_TYPE", "local")
    monkeypatch.setenv("MEDIA_STORAGE_PATH", str(tmp_path))
    monkeypatch.setenv("MEDIA_BASE_URL", "https://managed.example.test/core/media")
    monkeypatch.setenv("VIDEO_STUDIO_ENABLED", "true")
    monkeypatch.setenv("VIDEO_PUBLICATION_ENABLED", "true")
    Base.metadata.drop_all(ENGINE)
    init_db()
    return tmp_path


def key(value):
    return sha256(value.encode()).hexdigest()


def evidence(name, asset_id):
    return buffer.VerifiedMaterials(asset_ids=[asset_id], evidence_id=uuid4(), fingerprint=key(name))


def slots(now):
    target = now.replace(second=0, microsecond=0) + timedelta(minutes=10)
    return buffer.ReleaseSlot(opens_at=now - timedelta(minutes=1), slot_at=target, deadline_at=target)


@pytest.mark.parametrize("other_preparation", ["failed", "running"])
def test_multilingual_video_uses_authorized_sources_and_claims_one_existing_output_set(
        ready_database, monkeypatch, other_preparation):
    with SESSION_LOCAL() as db:
        tenant = str(uuid4())
        db.add(TenantOrm(id=tenant, name="Video workspace"))
        db.flush()
        from postbridge.infrastructure.crypto.credentials import encrypt_credential_secret
        source = str(uuid4())
        target_ids = [str(uuid4()), str(uuid4())]
        db.add(ChannelOrm(id=source, tenant_id=tenant, platform="postbridge", title="Video source",
                          kind="source", status="connected", external_id=f"pb/{tenant}"))
        db.add_all(ChannelOrm(id=target, tenant_id=tenant, platform="youtube", title=f"Video {index}",
                              kind="destination", status="connected", external_id=f"confirmed-{index}")
                   for index, target in enumerate(target_ids))
        db.flush()
        target_bridges = [str(uuid4()), str(uuid4())]
        for index, target in enumerate(target_ids):
            db.add(ChannelCredentialOrm(id=str(uuid4()), tenant_id=tenant, channel_id=target,
                auth_type="oauth", status="active", encrypted_secret=encrypt_credential_secret(json.dumps(
                    {"channel_id": f"confirmed-{index}", "access_token": "fixture"}))))
            db.add(BridgeOrm(id=target_bridges[index], tenant_id=tenant, saas_user_id="actor",
                source_channel_id=source, target_channel_id=target, status="active", mode="live_sync", settings_json={
                    "video_delivery": {"format": "short", "visibility": "private", "made_for_kids": False,
                                       "contains_synthetic_media": True},
                }))
        db.commit()
        targets = {"en": target_bridges[:1], "ru": target_bridges[1:]}
        fingerprints = {route["id"]: route["settings_hash"] for route in schedule_bridges(db, tenant, source)["items"]}
        policy = {"confirmed": True, "bridge_ids": target_bridges, "expected_bridges": fingerprints,
                  "language_bridge_ids": targets, "caption": "A verified video"}
        task_id = str(uuid4())
        now = datetime.now(UTC)
        occurrence = slots(now)
        due = occurrence.slot_at - timedelta(minutes=10)
        material_ids = [str(uuid4()) for _ in range(3)]
        for asset_id in material_ids:
            path = ready_database / f"{asset_id}.png"
            path.write_bytes(PNG)
            db.add(MediaAssetOrm(id=asset_id, tenant_id=tenant, object_key=path.name,
                                 content_type="image/png", byte_size=len(PNG)))
        config = {"auto_publication": policy, "production_lead_minutes": 10, "request_key": "video-schedule",
                  "video": {"brief": "Portfolio", "request_key": "video-schedule", "language": "en",
                            "scenes": [{"asset_id": material_ids[0]}]},
                  "variants": [{"language": "ru", "voice": "Kore"}]}
        task = AgentTaskOrm(id=task_id, tenant_id=tenant, channel_id=source, mode="video_autopilot", status="active",
            autonomy_mode="draft_approval", created_by="actor", schedule_cron="* * * * *", timezone="Europe/London",
            next_run_at=due, goal_text="Portfolio", task_config_json=json.dumps(config))
        db.add(task)
        db.commit()

        options = buffer.ReadyBufferSettings(horizon=3, max_attempts=3, sources=[
            {"source_id": "permitted-primary", "query": "city in the approved year"},
            {"source_id": "permitted-primary", "query": "transport within the same year"},
            {"source_id": "permitted-alternative", "query": "verified city archive"},
            {"source_id": "permitted-alternative", "query": "bounded out of this cycle"},
        ])
        with pytest.raises(ValidationError) as unavailable:
            buffer.configure_by_owner(db, tenant, task_id, "actor", options)
        assert unavailable.value.code == "MATERIAL_SOURCE_INVALID"
        assert not buffer.enabled(db, task)
        # Seed the already-approved stock directly to exercise the claimant.
        # Ordinary enrollment with a real material source is covered separately.
        buffer.configure(db, tenant, task_id, options)
        candidate = evidence("unique-a", material_ids[0])
        calls = []

        def initial(probe):
            calls.append((probe.source_id, probe.query))
            if probe.query == "city in the approved year":
                return [evidence("unavailable", str(uuid4()))]
            if probe.query == "transport within the same year":
                return [candidate, candidate]
            return []

        release_id, = buffer.refill(db, tenant, task_id, initial)
        assert len(calls) == 3 and calls[-1] == ("permitted-alternative", "verified city archive")
        observed = buffer.status(db, tenant, task_id)
        assert (observed["materials_ready"], observed["issues_ready"]) == (1, 0)
        assert observed["last_shortage"] == {"stage": "materials", "code": "READY_BUFFER_MATERIALS_SHORT",
                                             "attempts": 3, "slots_missing": 3}

        def complete_materials(probe):
            return [candidate, evidence("unique-b", material_ids[1]), evidence("unique-c", material_ids[2])]

        assert len(buffer.refill(db, tenant, task_id, complete_materials)) == 2
        assert buffer.status(db, tenant, task_id)["materials_ready"] == 3

        def budget_denied(*_):
            raise ValidationError(code="VIDEO_SCHEDULE_RUN_BUDGET", message="Fixture budget exhausted")

        assert not buffer.stage_production(db, tenant, task_id, release_id, budget_denied)
        assert buffer.status(db, tenant, task_id)["last_shortage"]["stage"] == "budget"
        assert not buffer.refill(db, tenant, task_id,
            lambda *_: pytest.fail("A full material buffer must not probe new sources"))
        assert buffer.status(db, tenant, task_id)["last_shortage"]["code"] == "VIDEO_SCHEDULE_RUN_BUDGET"

        run_id = str(uuid4())
        batch_id = str(uuid4())
        db.add(AgentRunOrm(id=run_id, tenant_id=tenant, channel_id=source, agent_task_id=task_id,
                           graph_name="video_autopilot", status="awaiting_review"))
        db.add(VideoBatchOrm(id=batch_id, tenant_id=tenant, request_key="multi-fixture", request_hash=key("batch"),
            kind="original", status="succeeded", created_by="actor", policy_json={}))
        db.flush()
        db.add(VideoAgentExecutionOrm(id=run_id, tenant_id=tenant, task_id=task_id, batch_id=batch_id,
            occurrence_key="buffer-preparation", input_snapshot={"created_by": "actor", "auto_publication": policy,
                "material_selection": {"frames": [{"asset_id": material_ids[0]}]}}))
        db.commit()
        assert buffer.stage_production(db, tenant, task_id, release_id, lambda *_: {"kind": "video", "run_id": run_id})
        assert not buffer.register_ready(db, tenant, task_id, release_id)

        for index, language in enumerate(("en", "ru")):
            project = create_project(db, tenant, VideoCreate(brief="Portfolio", request_key=f"video-{language}-key",
                language=language, scenes=[{"asset_id": material_ids[0]}]))
            revision = project["current"]
            job = db.get(VideoProductionJobOrm, revision["job_id"])
            asset_id = str(uuid4())
            (ready_database / f"{asset_id}.mp4").write_bytes(b"fixture video output".ljust(100, b" "))
            db.add(MediaAssetOrm(id=asset_id, tenant_id=tenant, object_key=f"{asset_id}.mp4",
                                 content_type="video/mp4", byte_size=100))
            db.flush()
            job.output_asset_id, job.status, job.progress_json = asset_id, "succeeded", {"output_duration_seconds": 5}
            db.add(VideoBatchItemOrm(id=str(uuid4()), batch_id=batch_id, position=index, project_id=project["id"],
                revision_id=revision["id"], status="succeeded", payload_json={}))
            db.commit()
            prepare_post_draft(db, tenant, project["id"], PrepareVideoPost(expected_version=1, caption=policy["caption"]))
        assert buffer.register_ready(db, tenant, task_id, release_id)
        assert buffer.status(db, tenant, task_id)["issues_ready"] == 1
        # The newer prepared issue is still missing an image. A failed
        # production or provider readback can never become this slot's output.
        blocked = db.scalar(select(ReadyReleaseOrm).where(
            ReadyReleaseOrm.task_id == task_id, ReadyReleaseOrm.status == "materials_ready")
            .order_by(ReadyReleaseOrm.created_at, ReadyReleaseOrm.id).limit(1))
        blocked_run_id = str(uuid4())
        db.add(AgentRunOrm(id=blocked_run_id, tenant_id=tenant, channel_id=source, agent_task_id=task_id,
            graph_name="video_autopilot", status=other_preparation, error_code=(
                "VIDEO_IMAGE_GENERATION_REJECTED" if other_preparation == "failed" else None)))
        db.flush()
        db.add(VideoAgentExecutionOrm(id=blocked_run_id, tenant_id=tenant, task_id=task_id,
            occurrence_key="buffer-awaiting-image", input_snapshot={"created_by": "actor",
                "auto_publication": policy, "ready_buffer_preparation": True}))
        db.flush()
        assert buffer.stage_production(db, tenant, task_id, blocked.id,
                                       lambda *_: {"kind": "video", "run_id": blocked_run_id})
        blocked_id = blocked.id
        db.commit()

    barrier = Barrier(2, timeout=10)

    def bind(_):
        with SESSION_LOCAL() as db:
            barrier.wait()
            result = buffer.claim(db, tenant, task_id, occurrence, now=now)
            db.commit()
            return result

    with ThreadPoolExecutor(max_workers=2) as workers:
        accepted = list(workers.map(bind, range(2)))
    assert {x["release_id"] for x in accepted} == {release_id}
    assert sorted(x["replay"] for x in accepted) == [False, True]
    outputs = accepted[0]["issue"]["outputs"]
    assert {out["language"]: out["approval"]["bridge_ids"] for out in outputs} == targets
    with monkeypatch.context() as sandbox:
        sandbox.setenv("POSTBRIDGE_APP_MODE", "saas")
        with SESSION_LOCAL() as db:
            assert enqueue_video_agent_run(db, tenant_id=tenant, task_id=task_id, scheduled=True, now=now) is None
            assert buffer.status(db, tenant, task_id)["last_shortage"]["code"] == "READY_BUFFER_HOSTED_VIDEO_ADMISSION_REQUIRED"
            assert db.scalar(select(func.count()).select_from(PublicationPlanOrm)) == 0
            db.rollback()
    with SESSION_LOCAL() as db:
        assert db.scalar(select(func.count()).select_from(PublicationPlanOrm)) == 0
        accepted_run = enqueue_video_agent_run(db, tenant_id=tenant, task_id=task_id, scheduled=True, now=now)
        assert accepted_run and accepted_run.id == run_id
        db.commit()
        assert enqueue_video_agent_run(db, tenant_id=tenant, task_id=task_id, scheduled=True, now=now) is None
        plans = db.scalars(select(PublicationPlanOrm)).all()
        assert len(plans) == 2 and {plan.publish_at for plan in plans} == {occurrence.slot_at}
        assert db.scalar(select(func.count()).select_from(AgentRunOrm)) == 2
        ready_claim = db.get(ReadyReleaseOrm, release_id)
        assert ready_claim.status == "claimed"
        blocked = db.get(ReadyReleaseOrm, blocked_id)
        assert blocked.status == "preparing" and blocked.slot_at is None
        assert db.get(AgentRunOrm, blocked_run_id).status == other_preparation

        # A subsequent due slot has no remaining ready set. It advances and
        # records a shortage without enqueuing a fresh producer or delivery.
        next_due = db.get(AgentTaskOrm, task_id).next_run_at
        assert enqueue_video_agent_run(db, tenant_id=tenant, task_id=task_id, scheduled=True, now=next_due) is None
        db.commit()
        assert db.scalar(select(func.count()).select_from(AgentRunOrm)) == 2
        assert db.scalar(select(func.count()).select_from(PublicationPlanOrm)) == 2
        assert db.scalar(select(func.count()).select_from(PublicationTargetOrm)) == 2
        assert buffer.status(db, tenant, task_id)["issues_ready"] == 0


def test_editorial_buffer_different_horizon_consent_and_slot_replay(ready_database, monkeypatch):
    from postbridge.services import editorial_media

    tenant, task_id, _, content, target, _ = _editorial("max")
    other, other_task, *_ = _editorial("telegram")
    now = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)

    class SlotClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (now + timedelta(seconds=1)).astimezone(tz)

    monkeypatch.setattr(editorial_media, "datetime", SlotClock)
    due = now.isoformat()
    occurrence = buffer.ReleaseSlot(opens_at=now, slot_at=now, deadline_at=now + timedelta(minutes=5))
    with SESSION_LOCAL() as db:
        db.get(AgentTaskOrm, task_id).next_run_at = now
        db.commit()
        assert buffer.claim(db, tenant, task_id, occurrence, now=now) == {"state": "disabled"}
        asset = db.scalar(select(MediaAssetOrm).where(MediaAssetOrm.tenant_id == tenant))
        old = db.get(ContentItemOrm, content)
        selected = str(uuid4())
        db.add(ContentItemOrm(id=selected, tenant_id=tenant, source_type="postbridge", status="draft",
                              title="Prepared issue", body_markdown="A different approved draft",
                              media_url=old.media_url, media_urls=old.media_urls))
        db.flush()
        buffer.configure(db, tenant, task_id, buffer.ReadyBufferSettings(horizon=1, max_attempts=2,
                         sources=[{"source_id": "editorial-approved", "query": "one inspected cover"}]))
        release_id, = buffer.refill(db, tenant, task_id, lambda _: [evidence("image-cover", asset.id)])
        assert buffer.stage_production(db, tenant, task_id, release_id, lambda *_: {
            "kind": "editorial", "content_item_id": selected,
        })
        assert buffer.register_ready(db, tenant, task_id, release_id)
        assert buffer.claim(db, tenant, task_id, occurrence, now=occurrence.deadline_at)["state"] == "missed"
        assert buffer.claim(db, tenant, task_id, occurrence, now=now - timedelta(seconds=1))["state"] == "not_due"
        claimed = buffer.claim(db, tenant, task_id, occurrence, now=now)
        assert (claimed["release_id"], claimed["issue"]["target_channel_id"]) == (release_id, target)
        assert not claimed["replay"]
        assert buffer.status(db, other, other_task) == {"enabled": False}
        db.commit()
    with SESSION_LOCAL() as db:
        assert buffer.claim(db, tenant, task_id, occurrence, now=now) == {**claimed, "replay": True}
        db.commit()
    barrier = Barrier(2, timeout=10)

    def consume(_):
        with SESSION_LOCAL() as db:
            barrier.wait()
            return schedule_ready_draft(db, tenant_id=tenant, task_id=task_id, scheduled_for=due)

    with ThreadPoolExecutor(max_workers=2) as workers:
        result, = [attempt for attempt in workers.map(consume, range(2)) if attempt]
    with SESSION_LOCAL() as db:
        target_row = db.get(PublicationTargetOrm, result["publication_target_id"])
        assert (target_row.channel_id, target_row.status) == (target, "pending")
        plan = db.get(PublicationPlanOrm, target_row.publication_plan_id)
        assert plan.content_item_id == selected
        assert db.get(AgentTaskOrm, task_id).content_item_id == content
        draft = db.get(ContentItemOrm, selected)
        render = db.get(RenderVariantOrm, target_row.render_variant_id)
        payload = PostPayload(draft.id, render.body_text, draft.media_url, draft.media_urls)
        _set_article_media(db, draft, payload)
        task = db.get(AgentTaskOrm, task_id)
        binding = db.get(ReadyReleaseOrm, release_id)
        assert binding.policy_hash == buffer._policy(task, buffer._buffer(db, task))
        assert binding.slot_at == occurrence.slot_at
        assert binding.slot_deadline == occurrence.deadline_at
        assert buffer.permits_editorial_delivery(db, task, release_id=release_id,
            content_id=selected, target_id=target, slot=due, now=now + timedelta(seconds=1))
        assert verify_scheduled_target(db, target_row, draft, payload)
        assert not buffer.permits_editorial_delivery(db, db.get(AgentTaskOrm, task_id), release_id=release_id,
            content_id=selected, target_id=target, slot=due, now=occurrence.deadline_at)
        assert schedule_ready_draft(db, tenant_id=tenant, task_id=task_id, scheduled_for=due) == {}
        assert db.scalar(select(func.count()).select_from(PublicationTargetOrm)) == 1
        assert db.get(ReadyReleaseOrm, release_id).status == "claimed"
        db.commit()
    client = TestClient(app)
    path = f"/internal/service/agent/tasks/{task_id}/ready-buffer"
    auth = {"Authorization": "Bearer svc-test-secret"}
    assert client.get(path, headers={**auth, "X-Tenant-Id": tenant}).json()["issues_ready"] == 0
    assert client.get(path, headers={**auth, "X-Tenant-Id": other}).status_code == 404


def test_route_change_invalidates_ready_issue_before_claim(ready_database):
    tenant, task_id, due, content, target, _ = _editorial("telegram")
    now = datetime.fromisoformat(due)
    with SESSION_LOCAL() as db:
        asset = db.scalar(select(MediaAssetOrm).where(MediaAssetOrm.tenant_id == tenant))
        buffer.configure(db, tenant, task_id, buffer.ReadyBufferSettings(horizon=2, max_attempts=1,
                         sources=[{"source_id": "approved", "query": "primary photo"}]))
        release_id, = buffer.refill(db, tenant, task_id, lambda _: [evidence("unique", asset.id)])
        assert buffer.stage_production(db, tenant, task_id, release_id,
                                       lambda *_: {"kind": "editorial", "content_item_id": content})
        assert buffer.register_ready(db, tenant, task_id, release_id)
        bridge = db.scalar(select(BridgeOrm).where(BridgeOrm.target_channel_id == target))
        bridge.status = "paused"
        db.commit()
        result = buffer.claim(db, tenant, task_id, slots(now), now=now)
        assert result["state"] == "empty"
        assert result["last_shortage"]["code"] == "EDITORIAL_MEDIA_BRIDGE_CHANGED"
        assert db.get(ReadyReleaseOrm, release_id).status == "invalidated"
        assert db.scalar(select(func.count()).select_from(PublicationPlanOrm)) == 0
