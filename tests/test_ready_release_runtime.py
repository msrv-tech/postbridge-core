"""Replenishment and late completion through the ordinary producers with simulated providers."""

from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import func, select

from postbridge.api.main import app
from postbridge.db import SESSION_LOCAL
from postbridge.models.domain import (
    AgentRunOrm, AgentTaskOrm, ContentItemOrm, MediaGenerationJobOrm, PublicationPlanOrm,
    PublicationTargetOrm, VideoAgentExecutionOrm, VideoBatchItemOrm, VideoBatchOrm, VideoProductionJobOrm,
)
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.services import editorial_media, material_selections, ready_release_buffer as buffer, video_autopilot
from postbridge.services.ai_image_generation import ImageGenerationResult
from postbridge.services.ready_release_handoff import read_video_claim
from postbridge.services.ready_release_refill import prepare_finished_drafts, run_cycle
from postbridge.services.video_auto_publication import schedule_bridges
from postbridge.services.video_schedules import enqueue_video_agent_run, synchronize_video_agent_runs, utc
from postbridge.workers import media_generation_tasks, ready_release_tasks, video_batch_tasks, video_schedule_tasks, video_tasks
from tests.test_editorial_media_autopublish import _editorial
from tests.test_material_selections import selector, setup_catalogue, task, video_config
from tests.test_ready_release_buffer import ready_database  # noqa: F401
from tests.test_video_autopilot import auto  # noqa: F401
from tests.test_video_bridges import video_bridge
from tests.test_video_post_drafts import ready  # noqa: F401
from tests.test_video_publication import publication  # noqa: F401
from tests.test_video_speech import speech  # noqa: F401
from tests.test_video_studio import PNG, state  # noqa: F401


def _cycle(factory, tenant, schedule, now):
    with factory() as db:
        prepare_finished_drafts(db, schedule, tenant)
    with factory() as db:
        run_cycle(db, schedule, tenant, now=now)


def _run_video(factory, tenant, run_id):
    video_schedule_tasks.prepare_video_agent_run.run(run_id)
    with factory() as db:
        for _ in range(7):
            root = db.get(VideoAgentExecutionOrm, run_id).batch_id
            assert root is not None
            batches = db.scalars(select(VideoBatchOrm).where(VideoBatchOrm.tenant_id == tenant)).all()
            for batch in batches:
                if batch.id != root and batch.policy_json.get("root_batch_id") != root:
                    continue
                video_batch_tasks.advance_video_batch.run(batch.id)
                db.expire_all()
                items = db.scalars(select(VideoBatchItemOrm).where(VideoBatchItemOrm.batch_id == batch.id,
                    VideoBatchItemOrm.status == "running")).all()
                for item in items:
                    job = db.scalar(select(VideoProductionJobOrm).where(VideoProductionJobOrm.revision_id == item.revision_id))
                    video_tasks.process_video_job.run(job.id)
                    db.expire_all()
            synchronize_video_agent_runs(db)
            db.commit()
            if db.get(AgentRunOrm, run_id).status == "awaiting_review":
                return
        pytest.fail(f"Video did not complete: {db.get(AgentRunOrm, run_id).error_code}")


def test_early_video_enqueues_real_batch_and_late_outputs_get_next_exact_hosted_claim(speech, publication, monkeypatch):
    db, tenant, other, _, channels = publication
    factory = video_tasks.SESSION_LOCAL
    monkeypatch.setattr(video_batch_tasks, "SESSION_LOCAL", factory)
    monkeypatch.setattr(video_schedule_tasks, "SESSION_LOCAL", factory)
    first, second = [video_bridge(db, tenant, channel) for channel in channels]
    second.source_channel_id = first.source_channel_id
    db.commit()
    catalogue = setup_catalogue(monkeypatch, "fixture-archive", {"ferry": (1900, "Paris")})
    source = selector(db, tenant, first.source_channel_id, provider="fixture-archive",
                      queries=["miss", "ferry"], place="Paris")
    bridges = schedule_bridges(db, tenant, first.source_channel_id)["items"]
    policy = {"confirmed": True, "bridge_ids": [first.id, second.id],
        "expected_bridges": {b["id"]: b["settings_hash"] for b in bridges},
        "language_bridge_ids": {"ru": [first.id], "en": [second.id]}, "caption": "Archive profile"}
    schedule = task(db, tenant, first.source_channel_id, mode="video_autopilot", cron="*/15 * * * *",
                    config=video_config(source, language="ru", narration=True,
                        variants=[{"language": "en", "voice": "Charon"}], auto_publication=policy,
                        production_lead_minutes=5))
    early = datetime.now(UTC).replace(second=0, microsecond=0)
    due = early + timedelta(minutes=2)
    schedule.next_run_at = due
    schedule_id = schedule.id
    settings = buffer.ReadyBufferSettings(horizon=3, max_attempts=2, sources=[
        {"source_id": "fixture-archive", "query": "miss"}, {"source_id": "fixture-archive", "query": "ferry"}])
    assert buffer.configure_by_owner(db, tenant, schedule_id, "actor", settings)["issues_ready"] == 0
    db.commit()

    gateway = video_autopilot.gateway_json

    def fake_gateway(path, body, correlation):
        if path.endswith("/completions"):
            ctx = json.loads(next(message["content"] for message in body["messages"] if message["role"] == "user"))
            if ctx.get("required_asset_order"):
                plan = {"scenes": [{"asset_id": asset, "duration_seconds": 12 / len(ctx["required_asset_order"]), "caption": "Кадр",
                                    "narration_text": "История архивного снимка."} for asset in ctx["required_asset_order"]],
                        "publication": {"title": "Париж, 1900", "description": "Снимки города за 1900 год."}}
                return {"usage": {"total_tokens": 7}, "choices": [{"message": {"content": json.dumps(plan)}}]}
            if ctx.get("publication"):
                plan = {"scenes": [{"caption": "Archive frame", "narration_text": "An archive photograph."}
                                   for _ in ctx["scenes"]],
                        "publication": {"title": "Paris, 1900", "description": "Photographs of the city from 1900."}}
                return {"usage": {"total_tokens": 7}, "choices": [{"message": {"content": json.dumps(plan)}}]}
        return gateway(path, body, correlation)

    monkeypatch.setattr(video_autopilot, "gateway_json", fake_gateway)
    _cycle(factory, tenant, schedule_id, early)
    _cycle(factory, tenant, schedule_id, early)
    db.expire_all()
    item = db.scalar(select(ReadyReleaseOrm).where(ReadyReleaseOrm.task_id == schedule_id))
    release_id = item.id
    run_id = item.issue["production_receipt"]["run_id"]
    assert item.status == "preparing" and catalogue.queries == ["miss", "ferry"]
    assert utc(db.get(AgentTaskOrm, schedule_id).next_run_at) == due
    assert enqueue_video_agent_run(db, tenant_id=tenant, task_id=schedule_id, scheduled=True, now=due) is None
    db.commit()
    next_due = utc(db.get(AgentTaskOrm, schedule_id).next_run_at)
    assert next_due > due
    assert db.scalar(select(func.count()).select_from(PublicationPlanOrm)) == 0
    _run_video(factory, tenant, run_id)
    _cycle(factory, tenant, schedule_id, due + timedelta(minutes=1))
    db.expire_all()
    assert buffer.status(db, tenant, schedule_id)["issues_ready"] == 1

    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    monkeypatch.setenv("SAAS_BASE_URL", "https://saas.test")
    monkeypatch.setenv("STATUS_EVENT_WEBHOOK_TOKEN", "test-event")
    assert enqueue_video_agent_run(db, tenant_id=tenant, task_id=schedule_id, scheduled=True, now=next_due) is None
    db.commit()
    admitted = read_video_claim(db, tenant, schedule_id, release_id, now=next_due)
    assert admitted["state"] == "pending"
    assert {output["language"] for output in admitted["outputs"]} == {"en", "ru"}
    assert admitted["slot_at"] == (next_due + timedelta(minutes=5)).isoformat()
    assert db.scalar(select(func.count()).select_from(PublicationTargetOrm)) == 0
    from postbridge.services import ready_release_handoff
    from postbridge.domain.errors import ValidationError
    from tests.test_video_studio import error

    with error("READY_BUFFER_NOT_FOUND"):
        read_video_claim(db, other, schedule_id, release_id)
    with error("READY_BUFFER_DEADLINE_MISSED"):
        read_video_claim(db, tenant, schedule_id, release_id, now=next_due + timedelta(minutes=5))
    with error("READY_BUFFER_CLAIM_CHANGED"):
        ready_release_handoff.approve_video_claim(db, tenant, schedule_id, release_id, "0" * 64, now=next_due)
    ordinary_approval = ready_release_handoff.approve_publication
    approved_ids = []
    def reject_second(*args, **kwargs):
        if approved_ids:
            raise ValidationError(code="VIDEO_APPROVAL_CONFLICT", message="Fixture rejected the second language")
        approved = ordinary_approval(*args, **kwargs)
        approved_ids.append(approved["approval_id"])
        return approved
    with monkeypatch.context() as sandbox:
        sandbox.setattr(ready_release_handoff, "approve_publication", reject_second)
        with error("VIDEO_APPROVAL_CONFLICT"):
            ready_release_handoff.approve_video_claim(db, tenant, schedule_id, release_id, admitted["claim_hash"], now=next_due)
    assert db.scalar(select(func.count()).select_from(PublicationTargetOrm)) == 0
    assert read_video_claim(db, tenant, schedule_id, release_id, now=next_due) == admitted
    result = ready_release_handoff.approve_video_claim(db, tenant, schedule_id, release_id, admitted["claim_hash"], now=next_due)
    db.commit()
    assert len(result["approvals"]) == 2 and result["state"] == "approved"
    assert ready_release_handoff.approve_video_claim(db, tenant, schedule_id, release_id, admitted["claim_hash"],
                                                     now=next_due + timedelta(minutes=10)) == result
    assert db.scalar(select(func.count()).select_from(PublicationTargetOrm)) == 2
    assert db.scalar(select(func.count()).select_from(AgentRunOrm).where(AgentRunOrm.agent_task_id == schedule_id)) == 1


    from postbridge.db import PublicationStatusEventOutboxOrm
    from postbridge.models.domain import VideoPublicationApprovalOrm
    from postbridge.models.ready_release import ReadyReleaseOutcomeOrm
    from postbridge.services.ready_release_outcomes import observe
    from postbridge.services.video_delivery_time import DELIVERY_GRACE, expire_pending

    first, second = db.scalars(select(ReadyReleaseOutcomeOrm).where(
        ReadyReleaseOutcomeOrm.task_id == schedule_id).order_by(ReadyReleaseOutcomeOrm.slot_at)).all()
    assert first.release_id is None and second.release_id == release_id
    observe(db, first, now=utc(first.deadline_at), hosted=True)
    assert first.state == "missed" and first.notice_state == "pending"
    targets = db.scalars(select(PublicationTargetOrm).order_by(PublicationTargetOrm.id)).all()
    sent, unmet = targets
    sent.status, sent.published_at, sent.external_post_id = "published", utc(second.slot_at), "fixture-provider-proof"
    db.flush()
    observe(db, second, now=utc(second.slot_at) + timedelta(seconds=1), hosted=True)
    assert second.state == "waiting" and second.notice_state is None
    assert utc(second.deadline_at) == utc(second.slot_at) + DELIVERY_GRACE
    approval = db.scalar(select(VideoPublicationApprovalOrm).where(
        VideoPublicationApprovalOrm.publication_plan_id == unmet.publication_plan_id))
    assert expire_pending(db, approval) == 1
    db.flush()
    event = db.scalar(select(PublicationStatusEventOutboxOrm).where(
        PublicationStatusEventOutboxOrm.publication_target_id == unmet.id))
    assert json.loads(event.payload_json)["publication_target"]["error"]["ready_buffer_release_id"] == release_id
    observe(db, second, now=utc(second.deadline_at), hosted=True)
    assert second.state == "missed" and second.notice_state == "pending"
    assert second.evidence["reason"] == "VIDEO_DELIVERY_MISSED"
    assert [channel["id"] for channel in second.evidence["channels"]] == [unmet.channel_id]
    assert sent.external_post_id == "fixture-provider-proof"
    assert db.scalar(select(func.count()).select_from(PublicationTargetOrm)) == 2


def test_early_editorial_waits_for_exact_image_job_and_settlement_then_claims_next_slot(ready_database, monkeypatch):
    tenant, schedule_id, _, original, target, _ = _editorial("max")
    other, *_ = _editorial("telegram")
    early = datetime.now(UTC).replace(second=0, microsecond=0)
    due = early + timedelta(minutes=1)

    class Clock(datetime):
        instant = due

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    monkeypatch.setattr(editorial_media, "datetime", Clock)
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    monkeypatch.setenv("SAAS_BASE_URL", "https://saas.test")
    monkeypatch.setenv("STATUS_EVENT_WEBHOOK_TOKEN", "test-event")
    monkeypatch.setenv("AI_GATEWAY_BASE_URL", "https://gitsell.tech/api/v1")
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "synthetic-gateway-token")
    monkeypatch.setattr(material_selections, "_assert_actor", lambda task: None)
    catalogue = setup_catalogue(monkeypatch, "fixture-library", {"garden": (1920, "Lisbon")})
    with SESSION_LOCAL() as db:
        schedule = db.get(AgentTaskOrm, schedule_id)
        schedule.next_run_at = due
        schedule.content_item_id = None
        src = selector(db, tenant, schedule.channel_id, provider="fixture-library", queries=["garden"], place="Lisbon")
        raw = json.loads(src.task_config_json)
        raw["materials"]["source"].update(min_frames=1, max_frames=1)
        src.task_config_json = json.dumps(raw)
        db.commit()
        source_id = src.id

    client = TestClient(app)
    path = f"/internal/service/agent/tasks/{schedule_id}/ready-buffer"
    auth = {"Authorization": "Bearer svc-test-secret", "X-Tenant-Id": tenant}
    settings = {"enabled": True, "actor_user_id": "owner", "horizon": 1, "max_attempts": 1,
        "sources": [{"source_id": "fixture-library", "query": "garden"}], "material_source_task_id": source_id,
        "generate_image": True, "editorial_language": "en"}
    assert client.put(path, headers={**auth, "X-Tenant-Id": other}, json=settings).status_code == 404
    assert client.put(path, headers={"X-Tenant-Id": tenant}, json=settings).status_code == 403
    assert client.put(path, headers=auth, json={**settings, "actor_user_id": "another"}).status_code == 403
    assert client.put(path, headers=auth, json=settings).status_code == 200
    dispatched = []
    monkeypatch.setattr(ready_release_tasks.refill_ready_buffer, "delay", lambda *args: dispatched.append(args))
    assert ready_release_tasks.dispatch_ready_buffers.run() == 1
    assert dispatched == [(schedule_id, tenant)]
    with SESSION_LOCAL() as db:
        verified, count = material_selections.verify_for_buffer(db, tenant, source_id,
            [buffer.SourceProbe.model_validate(settings["sources"][0])], consumer_id=schedule_id,
            used_selection_ids=set(), image_only=True)
        assert verified and count == 1
        # A committed catalogue result may survive a lost refill acknowledgement.
        db.commit()
    _cycle(SESSION_LOCAL, tenant, schedule_id, early)
    _cycle(SESSION_LOCAL, tenant, schedule_id, early)
    assert catalogue.queries == ["garden"]

    with SESSION_LOCAL() as db:
        job_id = db.scalar(select(MediaGenerationJobOrm.id).where(MediaGenerationJobOrm.tenant_id == tenant))
        assert job_id
        empty = editorial_media.schedule_ready_draft(db, tenant_id=tenant, task_id=schedule_id, scheduled_for=due.isoformat())
        assert empty.get("diagnostic") and db.scalar(select(func.count()).select_from(PublicationPlanOrm)) == 0
        next_due = db.get(AgentTaskOrm, schedule_id).next_run_at

    billing, generated = [], []

    def billing_api(_, job, *, action):
        billing.append((job, action))
        if action == "authorize":
            return httpx.Response(200, json={"job_id": job, "authorized": True,
                "generation_mode": {"mode": "gemini", "revision": 1}})
        return httpx.Response(200, json={"job_id": job, "status": "completed",
            "usage_tokens_charged": 7, "idempotency_key": f"core-media-generation-job:{job}"})

    def generate_fixture(*, request_key, payload, **_):
        assert request_key == job_id and payload["model"] == "gemini-2.5-flash-image"
        generated.append(request_key)
        return ImageGenerationResult(PNG, "image/png", 7)

    monkeypatch.setattr(media_generation_tasks.editorial_image_billing, "_call", billing_api)
    monkeypatch.setattr(media_generation_tasks.hosted_image_generation, "generate_image", generate_fixture)
    assert media_generation_tasks.process_media_generation_job_task.run(job_id)["status"] == "completed"
    assert media_generation_tasks.process_media_generation_job_task.run(job_id)["status"] == "completed"
    _cycle(SESSION_LOCAL, tenant, schedule_id, due + timedelta(minutes=1))
    assert client.get(path, headers=auth).json()["issues_ready"] == 0
    assert media_generation_tasks.settle_editorial_image_billing_task.run(job_id)
    _cycle(SESSION_LOCAL, tenant, schedule_id, due + timedelta(minutes=2))
    assert client.get(path, headers=auth).json()["issues_ready"] == 1
    Clock.instant = next_due
    with SESSION_LOCAL() as db:
        delivered = editorial_media.schedule_ready_draft(db, tenant_id=tenant, task_id=schedule_id,
                                                          scheduled_for=next_due.isoformat())
        assert editorial_media.schedule_ready_draft(db, tenant_id=tenant, task_id=schedule_id,
                                                     scheduled_for=next_due.isoformat()) == {}
        assert delivered["content_item_id"] != original
        assert db.get(PublicationTargetOrm, delivered["publication_target_id"]).channel_id == target
        assert db.get(ContentItemOrm, delivered["content_item_id"]).media_url == db.get(MediaGenerationJobOrm, job_id).url
        assert db.scalar(select(func.count()).select_from(MediaGenerationJobOrm)) == 1
    assert billing == [(job_id, "authorize"), (job_id, "account")]
    assert len(generated) == 1


def test_expired_hosted_claim_retries_original_accounting_until_saas_ack(ready_database, monkeypatch):
    tenant, schedule_id, *_ = _editorial("telegram")
    release_id = str(uuid4())
    past = datetime.now(UTC) - timedelta(minutes=5)
    with SESSION_LOCAL() as db:
        buffer.configure(db, tenant, schedule_id, buffer.ReadyBufferSettings(horizon=1, max_attempts=1,
            sources=[{"source_id": "archive", "query": "fixture"}]))
        task = db.get(AgentTaskOrm, schedule_id)
        db.add(ReadyReleaseOrm(id=release_id, task_id=schedule_id, status="claimed", material={},
            material_fingerprint="e" * 64, policy_hash=buffer._policy(task, buffer._buffer(db, task)),
            issue={"binding": {"actor_user_id": "owner", "deliverable": {"kind": "video"}}},
            slot_at=past, slot_deadline=past, next_admission_at=past))
        db.commit()
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    monkeypatch.setenv("SAAS_BASE_URL", "https://saas.test")
    monkeypatch.setenv("STATUS_EVENT_WEBHOOK_TOKEN", "test-event")
    attempted = []

    def callback(request):
        assert request.url.path == "/internal/video/ready-buffer-claim"
        attempted.append(json.loads(request.content))
        if len(attempted) == 1:
            raise httpx.ReadTimeout("Lost receipt")
        return httpx.Response(200, json={"state": "expired", "release_id": release_id})

    client = httpx.Client
    monkeypatch.setattr(ready_release_tasks.httpx, "Client", lambda **kw: client(**kw, transport=httpx.MockTransport(callback)))
    ready_release_tasks.request_ready_admission.run(schedule_id, tenant, release_id)
    ready_release_tasks.request_ready_admission.run(schedule_id, tenant, release_id)
    assert len(attempted) == 1
    with SESSION_LOCAL() as db:
        item = db.get(ReadyReleaseOrm, release_id)
        assert utc(item.next_admission_at) > datetime.now(UTC)
        assert not item.issue.get("saas_admission_receipt")
        item.next_admission_at = past
        db.commit()
    ready_release_tasks.request_ready_admission.run(schedule_id, tenant, release_id)
    assert attempted == [{"tenant_id": tenant, "task_id": schedule_id, "release_id": release_id}] * 2
    with SESSION_LOCAL() as db:
        item = db.get(ReadyReleaseOrm, release_id)
        assert item.next_admission_at is None
        assert item.issue["saas_admission_receipt"] == {"state": "expired", "release_id": release_id}
