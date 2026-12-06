"""Scheduled recovery through the render, provider receipt and target state machines."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import json
from threading import Event
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from postbridge.db import SESSION_LOCAL
from postbridge.domain.errors import ExternalApiError, ValidationError
from postbridge.integrations.video_delivery import VideoDeliveryReceipt
from postbridge.models.domain import (
    AgentRunOrm, AgentTaskOrm, ChannelOrm, MediaAssetOrm, PublicationTargetOrm, VideoAgentExecutionOrm,
    VideoPostDraftOrm, VideoProductionJobOrm,
)
from postbridge.services import editorial_media, publication_delivery_state, ready_release_buffer as buffer
from postbridge.services.publication_target_executor import PublicationTargetExecutor
from postbridge.services.video_auto_publication import approve_auto_post, auto_approval, schedule_bridges
from postbridge.services.video_autopilot import VideoAutopilot
from postbridge.services.video_batches import VoiceBatchCreate, create_voice_batch, get_batch
from postbridge.services.video_publication import publication_view, retry_failed_target
from postbridge.services.video_stage_recovery import RECOVERY
from postbridge.services.video_studio import create_project, get_project
from postbridge.workers import video_batch_tasks, video_tasks
from tests.test_editorial_media_autopublish import _editorial
from tests.test_ready_release_buffer import evidence, ready_database  # noqa: F401
from tests.test_video_auto_publication import automatic  # noqa: F401
from tests.test_video_autopilot import auto, mock_gateway, request as video_request  # noqa: F401
from tests.test_video_bridges import video_bridge
from tests.test_video_image_readback import _install_transport, _past_lease, _provider_id, _success, keyed  # noqa: F401
from tests.test_video_post_drafts import ready  # noqa: F401
from tests.test_video_publication import publication  # noqa: F401
from tests.test_video_speech import make as make_narrated, speech  # noqa: F401
from tests.test_video_studio import error, state  # noqa: F401


def scheduled_execution(db, tenant, project_id, request_key):
    task, channel, run = [str(uuid4()) for _ in range(3)]
    db.add(ChannelOrm(id=channel, tenant_id=tenant, platform="postbridge", kind="source", status="connected",
                      title="Fixture channel", external_id=f"pb/{channel}"))
    db.flush()
    db.add(AgentTaskOrm(id=task, tenant_id=tenant, channel_id=channel, status="active", mode="video_autopilot",
                        created_by="operator", goal_text="Fixture video"))
    db.flush()
    db.add(AgentRunOrm(id=run, tenant_id=tenant, channel_id=channel, agent_task_id=task, graph_name="video_autopilot",
                       trigger_type="scheduled", status="running"))
    db.flush()
    db.add(VideoAgentExecutionOrm(id=run, tenant_id=tenant, task_id=task, project_id=project_id,
                                  occurrence_key=f"slot:{run}", input_snapshot={
                                      "created_by": "operator", "video": {"request_key": request_key}}))
    db.commit()
    return run


def refusal(key, *, status_code=200, units=0, code="IMAGE_UPSTREAM_ERROR", called=True):
    return httpx.Response(status_code, json={"request_key": key, "status": "terminal_rejected",
        "id": _provider_id(key), "billed_gt": units, "detail": {"code": code, "upstream_called": called}})


def test_scheduled_frame_retries_once_and_recovers_lost_second_ack(keyed, monkeypatch):
    db, tenant, _ = keyed
    body = video_request()
    project = create_project(db, tenant, body)
    scheduled_execution(db, tenant, project["id"], body.request_key)
    job = project["current"]["job_id"]
    first = f"video:{job}:image:0"
    retry = first + ":retry-1"
    sibling = f"video:{job}:image:1"
    storyboard = mock_gateway(monkeypatch)
    calls = []
    budget = []
    sending, interrupted = Event(), Event()
    authorize = VideoAutopilot.authorize

    def authorize_record(engine):
        budget.append(engine.spent())
        authorize(engine)

    def transport(request):
        if request.method == "GET":
            key = request.url.path.rsplit("/", 1)[-1]
            calls.append(("GET", key))
            if key == first:
                # The replacement must use the credential that read the original receipt.
                monkeypatch.setenv("AI_GATEWAY_API_KEY", "rotated-different-payer")
                return refusal(key)
            return httpx.Response(200, json=_success(key))
        key = request.headers["X-Correlation-Id"]
        calls.append(("POST", key))
        if key == first:
            return refusal(key, status_code=502)
        if key == retry:
            assert request.headers["Authorization"] == "Bearer fixture-proxy-token"
            with video_tasks.SESSION_LOCAL() as check:
                step = check.get(VideoProductionJobOrm, job).progress_json["steps"]["image:0"]
                assert step["correlation_id"] == retry and step["state"] == "started"
                assert step["first_attempt"]["units"] == 0 and step["first_attempt"]["rejection_readback"]
            sending.set()
            assert interrupted.wait(10)
            raise KeyboardInterrupt("Stop worker after the second request")
        return httpx.Response(200, json=_success(key))

    monkeypatch.setattr(VideoAutopilot, "authorize", authorize_record)
    _install_transport(monkeypatch, transport)
    with ThreadPoolExecutor(max_workers=2) as workers:
        original = workers.submit(video_tasks.process_video_job.run, job)
        try:
            assert sending.wait(10)
            workers.submit(video_tasks.process_video_job.run, job).result(timeout=10)
        finally:
            interrupted.set()
        with pytest.raises(KeyboardInterrupt):
            original.result(timeout=10)
    assert calls == [("POST", first), ("GET", first), ("POST", retry)]
    db.expire_all()
    waiting = get_project(db, tenant, project["id"])["current"]
    assert waiting["usage"]["uncertain"]
    assert len(calls) == 3  # Read-only status did not even contact the gateway.
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "fixture-proxy-token")
    _past_lease(db, job)
    video_tasks.process_video_job.run(job)
    video_tasks.process_video_job.run(job)
    db.expire_all()
    completed = get_project(db, tenant, project["id"])["current"]
    assert completed["status"] == "succeeded" and completed["output_asset_id"]
    assert calls == [("POST", first), ("GET", first), ("POST", retry), ("GET", retry), ("POST", sibling)]
    assert [row["billed_gt"] for row in completed["image_operations"]] == [0, 20, 20]
    assert completed["usage"]["tokens_charged"] == 50 and not completed["usage"]["uncertain"]
    assert len(storyboard) == 1 and budget == [0, 10, 10, 30]


@pytest.mark.parametrize("reason,gets", [("charged", 0), ("interrupted-upstream", 0), ("uncertain-read", 1), ("budget", 1),
                                           ("second-rejection", 1), ("revoked", 1), ("receipt-mismatch", 1)])
def test_frame_requires_authoritative_zero_and_a_fresh_budget(keyed, monkeypatch, reason, gets):
    db, tenant, _ = keyed
    body = video_request()
    project = create_project(db, tenant, body)
    run = scheduled_execution(db, tenant, project["id"], body.request_key)
    job = project["current"]["job_id"]
    key = f"video:{job}:image:0"
    mock_gateway(monkeypatch)
    calls, budgets = [], []
    authorize = VideoAutopilot.authorize

    def authorization(engine):
        budgets.append(engine.spent())
        if reason == "budget" and len(budgets) == 3:
            raise ValidationError(code="VIDEO_BUDGET_NOT_AUTHORIZED", message="Fixture denied a fresh budget check")
        authorize(engine)

    def transport(request):
        if request.method == "POST":
            sent = request.headers["X-Correlation-Id"]
            calls.append(("POST", sent))
            return refusal(sent, status_code=502, units=7 if reason == "charged" else 0,
                           code="IMAGE_OPERATION_INTERRUPTED" if reason == "interrupted-upstream" else "IMAGE_UPSTREAM_ERROR")
        calls.append(("GET", key))
        if reason == "uncertain-read":
            return httpx.Response(404, json={"detail": "unknown operation"})
        if reason == "receipt-mismatch":
            return refusal(key, units=7)
        if reason == "revoked":
            with video_tasks.SESSION_LOCAL() as session:
                task_id = session.get(AgentRunOrm, run).agent_task_id
                session.get(AgentTaskOrm, task_id).status = "paused"
                session.commit()
        return refusal(key)

    monkeypatch.setattr(VideoAutopilot, "authorize", authorization)
    _install_transport(monkeypatch, transport)
    video_tasks.process_video_job.run(job)
    video_tasks.process_video_job.run(job)
    db.expire_all()
    result = get_project(db, tenant, project["id"])["current"]
    expected = [("POST", key), *([("GET", key)] if gets else [])]
    if reason == "second-rejection":
        expected.append(("POST", key + ":retry-1"))
    assert calls == expected
    assert result["usage"]["tokens_charged"] == (17 if reason == "charged" else 10)
    if reason == "receipt-mismatch":
        assert result["status"] == "queued" and result["usage"]["uncertain"]
        assert result["image_operations"][0]["retry_readback_status"] == "receipt_mismatch"
        return
    assert result["status"] == "failed"
    assert result["error_code"] == ("VIDEO_BUDGET_NOT_AUTHORIZED" if reason == "budget" else "VIDEO_IMAGE_GENERATION_REJECTED")


def test_reassemble_only_one_language_using_durable_inputs(speech, monkeypatch):
    db, tenant, *_, speech_calls = speech
    original = make_narrated(speech)
    original_job = original["current"]["job_id"]
    run = scheduled_execution(db, tenant, original["id"], "existing-production")
    monkeypatch.setattr(video_batch_tasks, "SESSION_LOCAL", video_tasks.SESSION_LOCAL)
    batch = create_voice_batch(db, tenant, original["id"], VoiceBatchCreate(
        request_key=str(uuid4()), expected_version=1, source_version=1,
        variants=[{"language": "en"}, {"language": "ru", "voice": "Puck"}]), policy={"agent_run_id": run})
    batch_id = batch["id"]
    renderer = video_tasks.render_montage
    languages = []

    def flaky(scenes, sources, directory, *, options, **kwargs):
        language = options["language"]
        languages.append(language)
        if language == "ru" and languages.count("ru") == 1:
            raise RuntimeError("Simulated local render failure")
        return renderer(scenes, sources, directory, options=options, **kwargs)

    monkeypatch.setattr(video_tasks, "render_montage", flaky)
    video_batch_tasks.advance_video_batch.run(batch_id)
    db.expire_all()
    first = get_batch(db, tenant, batch_id)["items"][0]["job_id"]
    video_tasks.process_video_job.run(first)
    db.expire_all()
    first_output = db.get(VideoProductionJobOrm, first).output_asset_id
    assert first_output and db.get(VideoProductionJobOrm, original_job).status == "succeeded"
    video_batch_tasks.advance_video_batch.run(batch_id)
    db.expire_all()
    second = get_batch(db, tenant, batch_id)["items"][1]["job_id"]
    video_tasks.process_video_job.run(second)
    db.expire_all()
    waiting = db.get(VideoProductionJobOrm, second)
    assert waiting.stage == "assembly_recovery" and waiting.progress_json[RECOVERY]["assembly_retry"]
    assert all(scene.get("speech_asset_id") for scene in waiting.progress_json[RECOVERY]["assembly"]["scenes"])
    paid_before = len(speech_calls)
    video_tasks.process_video_job.run(second)
    _past_lease(db, second)
    video_tasks.process_video_job.run(second)
    video_tasks.process_video_job.run(first)
    video_batch_tasks.advance_video_batch.run(batch_id)
    db.expire_all()
    assert get_batch(db, tenant, batch_id)["status"] == "succeeded"
    assert db.get(VideoProductionJobOrm, first).output_asset_id == first_output
    assert db.get(VideoProductionJobOrm, second).output_asset_id
    assert len(speech_calls) == paid_before and languages == ["en", "ru", "ru"]


def test_scheduled_video_retries_only_rejected_target_with_checkpoint(automatic):
    db, tenant, _, post, first, run, task = automatic
    other = db.scalar(select(ChannelOrm).where(ChannelOrm.tenant_id == tenant, ChannelOrm.kind == "destination",
                                               ChannelOrm.id != first.target_channel_id))
    second = video_bridge(db, tenant, other, platform="instagram")
    second.source_channel_id = first.source_channel_id
    db.commit()
    routes = schedule_bridges(db, tenant, first.source_channel_id)["items"]
    config = json.loads(task.task_config_json)
    policy = {**config["auto_publication"], "bridge_ids": [first.id, second.id],
              "expected_bridges": {route["id"]: route["settings_hash"] for route in routes}}
    task.task_config_json = json.dumps({**config, "auto_publication": policy})
    execution = db.get(VideoAgentExecutionOrm, run.id)
    execution.input_snapshot = {**execution.input_snapshot, "auto_publication": policy}
    draft = db.scalar(select(VideoPostDraftOrm).where(VideoPostDraftOrm.content_item_id == post))
    job = db.scalar(select(VideoProductionJobOrm).where(VideoProductionJobOrm.revision_id == draft.revision_id))
    job.progress_json = {**job.progress_json, RECOVERY: {"run_id": run.id}}
    db.commit()
    approved = approve_auto_post(db, tenant, run.id, post, auto_approval(db, tenant, run.id, post))
    sent = next(row["id"] for row in approved["targets"] if row["platform"] == "youtube")
    missing = next(row["id"] for row in approved["targets"] if row["platform"] == "instagram")
    called = []

    class Publisher:
        def publish_video(self, slug, post, credentials, context):
            called.append(context.target_id)
            if context.target_id == missing and called.count(missing) == 1:
                context.save(phase="rejected")
                raise ExternalApiError(code="EXTERNAL_API_INSTAGRAM_REJECTED", message="Fixture rejected creation",
                                       source="instagram", retryable=False)
            return VideoDeliveryReceipt(f"accepted-{context.target_id}")

    executor = PublicationTargetExecutor(db, Publisher())
    assert executor.run(sent) == 1
    with pytest.raises(ExternalApiError) as rejected:
        executor.run(missing)
    assert rejected.value.code == "EXTERNAL_API_INSTAGRAM_REJECTED"
    from postbridge.services.video_delivery_state import VideoDeliveryContext
    from postbridge.models.domain import VideoPublicationApprovalOrm

    snapshot = db.get(VideoPublicationApprovalOrm, approved["approval_id"]).snapshot
    checkpoint = VideoDeliveryContext(db, missing, snapshot)
    checkpoint.save(container_id="accepted-provider-container")
    assert not next(row for row in publication_view(db, tenant, post)["targets"] if row["id"] == missing)["delivery_retry_safe"]
    with error("VIDEO_RETRY_UNSAFE"):
        retry_failed_target(db, tenant, post, missing)
    assert db.get(PublicationTargetOrm, missing).retry_count == 0
    checkpoint.save(container_id=None)
    assert next(row for row in publication_view(db, tenant, post)["targets"] if row["id"] == missing)["delivery_retry_safe"]
    assert retry_failed_target(db, tenant, post, missing) == retry_failed_target(db, tenant, post, missing)
    assert executor.run(missing) == 1 and executor.run(sent) == 0
    assert retry_failed_target(db, tenant, post, missing)["approval_id"] == approved["approval_id"]
    assert db.get(PublicationTargetOrm, missing).retry_count == 1 and called == [sent, missing, missing]


def test_buffered_editorial_reopens_only_proven_refusal_in_the_original_slot(ready_database, monkeypatch):
    tenant, task_id, _, content, _, _ = _editorial("max")
    due = datetime.now(UTC).replace(second=0, microsecond=0)
    due -= timedelta(minutes=due.minute % 5)

    class SlotClock(datetime):
        instant = due + timedelta(seconds=1)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    monkeypatch.setattr(editorial_media, "datetime", SlotClock)
    monkeypatch.setattr(publication_delivery_state, "datetime", SlotClock)
    with SESSION_LOCAL() as session:
        session.get(AgentTaskOrm, task_id).next_run_at = due
        session.commit()
        asset = session.scalar(select(MediaAssetOrm).where(MediaAssetOrm.tenant_id == tenant))
        buffer.configure(session, tenant, task_id, buffer.ReadyBufferSettings(horizon=1, max_attempts=1,
            sources=[{"source_id": "archive", "query": "verified cover"}]))
        release, = buffer.refill(session, tenant, task_id, lambda _: [evidence("editorial", asset.id)])
        assert buffer.stage_production(session, tenant, task_id, release,
                                       lambda *_: {"kind": "editorial", "content_item_id": content})
        assert buffer.register_ready(session, tenant, task_id, release)
        outcome = editorial_media.schedule_ready_draft(session, tenant_id=tenant, task_id=task_id, scheduled_for=due.isoformat())
        target_id = outcome["publication_target_id"]
        calls = []

        class Publisher:
            def publish_post(self, slug, post, credentials=None):
                calls.append(post.article_media)
                if len(calls) == 1:
                    raise ExternalApiError(code="EXTERNAL_API_TEST_REJECTED", message="Fixture confirmed no delivery",
                                           source="max", retryable=False,
                                           details={"publication_outcome": "rejected"})
                return "accepted-image"

        executor = PublicationTargetExecutor(session, Publisher())
        with pytest.raises(ExternalApiError) as rejected:
            executor.run(target_id)
        assert rejected.value.code == "EXTERNAL_API_TEST_REJECTED"
        SlotClock.instant = due + timedelta(minutes=5)
        with error("VALIDATION_PUBLICATION_RECONCILIATION_REQUIRED"):
            publication_delivery_state.prepare_manual_dispatch(session, session.get(PublicationTargetOrm, target_id))
        session.rollback()
        SlotClock.instant = due + timedelta(seconds=1)
        publication_delivery_state.prepare_manual_dispatch(session, session.get(PublicationTargetOrm, target_id))
        publication_delivery_state.prepare_manual_dispatch(session, session.get(PublicationTargetOrm, target_id))
        assert executor.run(target_id) == 1 and executor.run(target_id) == 0
        completed = session.get(PublicationTargetOrm, target_id)
        assert completed.external_post_id == "accepted-image" and completed.retry_count == 1
        assert len(calls) == 2 and calls[0] == calls[1] and calls[0]
