"""Original editorial preparation with real DB workers and a synthetic provider."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import json
from threading import Barrier, Event

import httpx
import httpx2
import pytest
from sqlalchemy import select

from postbridge.agent import service
from postbridge.agent.storage import upsert_agent_policy
from postbridge.db import SESSION_LOCAL
from postbridge.models.domain import AgentRunOrm, AgentTaskOrm, ContentItemOrm, MediaGenerationJobOrm, PublicationTargetOrm
from postbridge.models.ready_release import ReadyReleaseBufferOrm, ReadyReleaseOrm
from postbridge.services import editorial_media, material_selections, ready_release_buffer as buffer
from postbridge.services.ready_release_refill import run_cycle
from postbridge.services.video_schedules import utc
from postbridge.workers import media_generation_tasks as media, ready_release_tasks, tasks
from tests.test_editorial_media_autopublish import _age_job, _editorial, _gitsell_mock, _succeeded
from tests.test_editorial_sdk import candidate, isolated_gateway, provider  # noqa: F401
from tests.test_agent_sdk_runtime import reply
from tests.test_ready_release_buffer import ready_database  # noqa: F401


def _schedule(platform, due, title):
    tenant, task_id, _, previous, target, _ = _editorial(platform, with_image=False)
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        task.mode = "topic_scout"
        task.content_item_id = None
        task.max_candidates_per_run = 1
        task.next_run_at = due
        task.goal_text = title
        task.task_config_json = json.dumps({**json.loads(task.task_config_json),
            "prepare_original_editorial": True, "search_image_mode": "generate"})
        db.flush()
        assert buffer.configure_by_owner(db, tenant, task_id, "owner",
            buffer.PreparedEditorialSettings(source_mode="prepared_editorial", horizon=1, lead_minutes=9))["issues_ready"] == 0
        db.commit()
    return tenant, task_id, previous, target


def _at_slot(monkeypatch, due):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return due.astimezone(tz) if tz else due.replace(tzinfo=None)

    monkeypatch.setattr(editorial_media, "datetime", FixedClock)


def _cycle(task_id, tenant, now):
    with SESSION_LOCAL() as db:
        return run_cycle(db, task_id, tenant, now=now)


@pytest.mark.parametrize(("platform", "title", "body", "late", "sourced"), [
    ("telegram", "Library garden", "The library garden is ready for its anniversary.", False, True),
    ("max", "Readers' club", "The reading room is opening at its usual time.", True, True),
    ("telegram", "An imaginary garden meeting", "A fictional discussion about the library garden.", False, False),
])
def test_original_editorial_one_paid_attempt_and_one_exact_slot(ready_database, isolated_gateway, monkeypatch,
                                                               platform, title, body, late, sourced):
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    monkeypatch.setenv("SAAS_BASE_URL", "https://saas.example.test")
    monkeypatch.setenv("STATUS_EVENT_WEBHOOK_TOKEN", "test-token")
    monkeypatch.setattr(material_selections, "_assert_actor", lambda task: None)
    monkeypatch.setattr(service, "ensure_openai_compatible_provider", lambda *_: provider())
    text_started, allow_text = Event(), Event()
    text_calls, usage_events, enqueued = [], [], []
    now = datetime.now(UTC)
    due = (now + timedelta(minutes=5)).replace(second=0, microsecond=0)
    tenant, task_id, previous, target = _schedule(platform, due, title)
    if sourced:
        monkeypatch.setattr("postbridge.agent.operations.topics.collect_topic_evidence", lambda *args, **kwargs: [
            {"url": f"https://{host}.example.test/reading-room", "title": title,
             "text_excerpt": body, "published_at": now.isoformat()} for host in ("library", "bulletin", "community")
        ])

    def fake_sdk_request(request):
        text_calls.append(request.method)
        with SESSION_LOCAL() as db:
            item = db.scalar(select(ReadyReleaseOrm).where(ReadyReleaseOrm.task_id == task_id))
            assert item.status == "preparing" and item.issue["production_receipt"]["run_id"]
        text_started.set()
        assert allow_text.wait(5)
        return reply(None, tool=("submit_topics", {"candidates": [
            candidate(title, topic=title, body_markdown=body, summary=body),
        ]}))

    build = service.build_topic_researcher
    monkeypatch.setattr(service, "build_topic_researcher",
        lambda **kw: build(**kw, transport=httpx2.MockTransport(fake_sdk_request)))
    monkeypatch.setattr(tasks.publish_agent_run_usage_event_task, "delay",
                        lambda payload, correlation: usage_events.append(payload))
    monkeypatch.setattr(tasks.run_agent_task_task, "delay",
                        lambda *args, **kwargs: enqueued.append((args, kwargs)))
    assert _cycle(task_id, tenant, due - timedelta(minutes=10)) is None
    ready_release_tasks.refill_ready_buffer.run(task_id, tenant)
    assert len(enqueued) == 1
    args, kwargs = enqueued[0]
    release_id = kwargs["preparation_id"]
    assert _cycle(task_id, tenant, now + timedelta(minutes=1, seconds=5)) == release_id
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(tasks.run_agent_task_task.run, *args, **kwargs)
        try:
            assert text_started.wait(5)
            assert workers.submit(tasks.run_agent_task_task.run, *args, **kwargs).result(timeout=5) == {}
        finally:
            allow_text.set()
        result = first.result(timeout=5)
    assert text_calls == ["POST"]
    assert len(usage_events) == 1
    assert usage_events[0]["event_id"] == result["agent_run_id"]
    assert usage_events[0]["agent_run"]["billed_user_id"] == "owner"
    assert usage_events[0]["agent_run"]["total_tokens"] == 7
    if not sourced:
        assert result["status"] == "awaiting_review"
        assert any("blocked_risk_flag:no_sources" in item["reasons"] for item in result["guardrail_blocks"])
        with SESSION_LOCAL() as db:
            assert db.scalar(select(MediaGenerationJobOrm.id)) is None
            assert db.scalar(select(PublicationTargetOrm.id)) is None
            assert db.get(ReadyReleaseOrm, release_id).issue["production_receipt"]["diagnostic"] == "EDITORIAL_MEDIA_REVIEW_REQUIRED"
        return
    assert result["status"] == "completed", (result.get("guardrail_blocks"), result)
    receipt = result["auto_materialized"][0]
    draft_id, job_id = receipt["content_item_id"], receipt["media_generation_job_id"]
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        assert utc(task.next_run_at) == due and task.last_run_at is None
        assert db.get(ReadyReleaseOrm, release_id).issue["production_receipt"]["media_job_id"] == job_id
        assert db.get(ContentItemOrm, previous).status == "draft"
        assert db.get(ContentItemOrm, draft_id).body_markdown == body
        assert db.get(MediaGenerationJobOrm, job_id).request_payload["ready_buffer_release_id"] == release_id
        assert db.scalar(select(PublicationTargetOrm.id)) is None
        row = db.get(ReadyReleaseBufferOrm, task_id)
        row.next_refill_at = None
        db.commit()
    # A missing image cannot make the otherwise complete draft ready.
    _cycle(task_id, tenant, now)
    with SESSION_LOCAL() as db:
        assert buffer.status(db, tenant, task_id)["issues_ready"] == 0

    billing_calls, posted_charges = [], {}
    def billing(payload):
        action = payload["action"]
        billing_calls.append(action)
        assert payload["tenant_id"] == tenant
        if action == "authorize":
            return httpx.Response(200, json={"job_id": job_id, "authorized": True,
                "generation_mode": {"mode": "gemini", "revision": 1}})
        charge_key = f"core-media-generation-job:{job_id}"
        posted_charges.setdefault(charge_key, 240)
        return httpx.Response(200, json={"job_id": job_id, "status": "completed",
            "usage_tokens_charged": 240, "idempotency_key": charge_key})

    def gateway(method):
        if method == "POST":
            raise httpx.ReadTimeout("Lost provider acknowledgement")
        return httpx.Response(200, json=_succeeded(job_id))

    provider_calls = _gitsell_mock(monkeypatch, job_id, gateway, billing=billing)
    assert media.process_media_generation_job_task.run(job_id)["status"] == "running"
    assert media.process_media_generation_job_task.run(job_id)["status"] == "running"
    _age_job(job_id)
    _at_slot(monkeypatch, due)

    def race_slot():
        gate = Barrier(2)
        def worker():
            gate.wait(timeout=5)
            return tasks.run_agent_task_task.run(task_id, tenant, due.isoformat())
        with ThreadPoolExecutor(max_workers=2) as workers:
            return [job.result(timeout=5) for job in [workers.submit(worker), workers.submit(worker)]]

    if late:
        claimed = race_slot()
        assert all("publication_target_id" not in result for result in claimed)
        assert any(result.get("diagnostic") for result in claimed)

    assert media.reconcile_media_generation_job_task.run(job_id)["status"] == "completed"
    _cycle(task_id, tenant, now + timedelta(minutes=1))
    with SESSION_LOCAL() as db:
        assert buffer.status(db, tenant, task_id)["issues_ready"] == 0
    assert media.settle_editorial_image_billing_task.run(job_id) is True
    assert media.settle_editorial_image_billing_task.run(job_id) is False
    assert billing_calls == ["authorize", "account"] and list(posted_charges.values()) == [240]
    assert [verb for verb, _ in provider_calls] == ["POST", "GET"]

    if not late:
        _cycle(task_id, tenant, now + timedelta(minutes=2))
        claimed = race_slot()
        assert len([result["publication_target_id"] for result in claimed if result.get("publication_target_id")]) == 1
    assert tasks.run_agent_task_task.run(*args, **kwargs) == {}
    with SESSION_LOCAL() as db:
        targets = db.scalars(select(PublicationTargetOrm)).all()
        assert len(targets) == (0 if late else 1)
        if targets:
            assert targets[0].channel_id == target
            original = db.get(AgentTaskOrm, task_id)
            admission = {"release_id": release_id, "content_id": draft_id, "target_id": target,
                         "slot": due.isoformat(), "now": due}
            assert buffer.permits_editorial_delivery(db, original, **admission)
            upsert_agent_policy(db, tenant_id=tenant, channel_id=original.channel_id, policy_payload={"max_angle_pressure": 0.2})
            assert not buffer.permits_editorial_delivery(db, original, **admission)
            targets[0].status = "unknown"
            db.commit()
        assert db.get(ContentItemOrm, draft_id).media_url
        assert len(db.scalars(select(AgentRunOrm).where(AgentRunOrm.agent_task_id == task_id)).all()) == 1
        next_due = utc(db.get(AgentTaskOrm, task_id).next_run_at)
    assert tasks.run_agent_task_task.run(task_id, tenant, due.isoformat()) == {}
    if late:
        _at_slot(monkeypatch, next_due)
        assert "publication_target_id" not in tasks.run_agent_task_task.run(task_id, tenant, next_due.isoformat())
        with SESSION_LOCAL() as db:
            assert db.scalar(select(PublicationTargetOrm.id)) is None


def test_preparation_does_not_run_on_disabled_mode_or_revoked_actor(ready_database, monkeypatch):
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    monkeypatch.setenv("SAAS_BASE_URL", "https://saas.example.test")
    monkeypatch.setenv("STATUS_EVENT_WEBHOOK_TOKEN", "test-token")
    monkeypatch.setattr(material_selections, "_assert_actor", lambda task: None)
    now = datetime.now(UTC)
    due = now + timedelta(minutes=3)
    tenant, task_id, *_ = _schedule("telegram", due, "Options")
    release_id = _cycle(task_id, tenant, now)

    def revoked(_):
        from postbridge.domain.errors import ValidationError

        raise ValidationError(code="MATERIAL_ACTOR_REVOKED", message="Fixture")
    monkeypatch.setattr(material_selections, "_assert_actor", revoked)
    assert tasks.run_agent_task_task.run(task_id, tenant, preparation_id=release_id) == {}
    with SESSION_LOCAL() as db:
        buffer.configure_by_owner(db, tenant, task_id, "owner", None)
        db.commit()
        assert db.scalar(select(AgentRunOrm.id)) is None
    _at_slot(monkeypatch, due)
    assert tasks.run_agent_task_task.run(task_id, tenant, due.isoformat()) == {
        "diagnostic": "READY_BUFFER_ORIGINAL_EDITORIAL_REQUIRED"}
