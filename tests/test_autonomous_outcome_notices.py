"""Slot notifications share a stable receipt and cannot submit late publications."""
from datetime import UTC, datetime, timedelta
import json

import httpx
import pytest
from sqlalchemy import select

from postbridge.db import SESSION_LOCAL
from postbridge.integrations.gitsell.image_generation import UNKNOWN
from postbridge.models.domain import (
    AgentTaskOrm, MediaGenerationJobOrm, PublicationPlanOrm, PublicationTargetOrm,
)
from postbridge.models.ready_release import ReadyReleaseOrm, ReadyReleaseOutcomeOrm
from postbridge.services import editorial_media, ready_release_buffer as buffer
from postbridge.services.ready_release_outcomes import outcome_key
from postbridge.services.ready_release_refill import run_cycle
from postbridge.services.video_schedules import enqueue_video_agent_run, utc
from postbridge.workers import ready_release_tasks
from tests.test_autonomous_topic_novelty import configure, configure_video, install_catalogue, new_source
from tests.test_editorial_media_autopublish import _editorial
from tests.test_ready_release_buffer import ready_database  # noqa: F401


@pytest.fixture
def clock(monkeypatch):
    stamps = [datetime.now(UTC).replace(second=0, microsecond=0)]

    class Time(datetime):
        @classmethod
        def now(cls, tz=None):
            return stamps[0].astimezone(tz) if tz else stamps[0].replace(tzinfo=None)

    monkeypatch.setattr(ready_release_tasks, "datetime", Time)
    monkeypatch.setattr(editorial_media, "datetime", Time)
    return stamps


def _hosted(monkeypatch):
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    monkeypatch.setenv("SAAS_BASE_URL", "https://saas.fixture.test")
    monkeypatch.setenv("STATUS_EVENT_WEBHOOK_TOKEN", "test-token")


def test_video_empty_slot_records_single_outcome_before_late_materials_and_replays_same_ack(
        ready_database, monkeypatch, clock):
    tenant, task_id, _, _, target, _ = _editorial("max")
    subject = "carriages deliver letters along the coast"
    provider = "notice-video"
    install_catalogue(monkeypatch, provider, {subject: (1910, "Paris")})
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        source = new_source(db, tenant, task.channel_id, provider, [subject], "Paris")
        configure_video(db, task, source)  # Variant configuration uses the ordinary agent scheduler.
        task.next_run_at = clock[0]
        db.flush()
        configure(db, task, source, provider, [subject])
        buffer.record_shortage(db, tenant, task_id, "VIDEO_SCHEDULE_MONTHLY_BUDGET", stage="budget", now=clock[0])
        db.commit()

    with monkeypatch.context() as hosted:
        _hosted(hosted)
        with SESSION_LOCAL() as db:
            assert enqueue_video_agent_run(db, tenant_id=tenant, task_id=task_id, scheduled=True, now=clock[0]) is None
            db.commit()
            assert enqueue_video_agent_run(db, tenant_id=tenant, task_id=task_id, scheduled=True, now=clock[0]) is None
            row, = db.scalars(select(ReadyReleaseOutcomeOrm)).all()
            key = row.id
            assert key == outcome_key(tenant, task_id, clock[0] + timedelta(minutes=5))
            assert row.release_id is None and row.state == "waiting"
            deadline = utc(row.deadline_at)
            assert buffer.status(db, tenant, task_id)["last_outcome"]["state"] == "waiting"
        requests = []
        logical_outbox = {}

        class Gateway:
            def __init__(self, *, timeout):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def post(self, url, *, headers, json):
                assert url == f"https://saas.fixture.test/internal/agent/ready-buffer-outcomes/{key}"
                assert headers == {"X-Core-Event-Token": "test-token"}
                requests.append(json)
                logical_outbox.setdefault(key, json)
                if len(requests) == 1:
                    raise httpx.ReadTimeout("Lost the callback acknowledgement after storing the notice")
                return httpx.Response(200, json={"outcome_id": key, "state": "queued"})

        hosted.setattr(ready_release_tasks.httpx, "Client", Gateway)
        ready_release_tasks.process_ready_outcome.run(key)
        assert not requests
        clock[0] = deadline
        ready_release_tasks.process_ready_outcome.run(key)
        ready_release_tasks.process_ready_outcome.run(key)
        assert len(requests) == 1
        pending = requests[0]
        assert pending["channels"] == [{"id": target, "title": "Only chosen target", "platform": "youtube"}]
        assert (pending["state"], pending["stage"], pending["reason"], pending["action"]) == (
            "missed", "budget", "VIDEO_SCHEDULE_MONTHLY_BUDGET", "stopped_for_slot")
        with SESSION_LOCAL() as db:
            assert db.get(ReadyReleaseOutcomeOrm, key).notice_state == "pending"
        clock[0] += timedelta(minutes=2)
        ready_release_tasks.process_ready_outcome.run(key)
        ready_release_tasks.process_ready_outcome.run(key)
        assert requests == [pending, pending] and len(logical_outbox) == 1

    # A later preparation may start for a future slot, without rebinding the missed slot.
    with SESSION_LOCAL() as db:
        run_cycle(db, task_id, tenant, now=clock[0])
        late, = db.scalars(select(ReadyReleaseOrm)).all()
        assert late.status == "preparing" and late.slot_at is None
        row = db.get(ReadyReleaseOutcomeOrm, key)
        assert row.state == "missed" and row.notice_state == "queued" and row.release_id is None
        assert db.scalars(select(PublicationPlanOrm)).all() == []


@pytest.mark.parametrize("final_status", ["published", "unknown"])
def test_editorial_preserves_the_original_target_and_reports_recovery_or_delivery(
        ready_database, monkeypatch, clock, final_status):
    tenant, task_id, due, _, channel, _ = _editorial("max")
    clock[0] = datetime.fromisoformat(due)
    subject = "market lights illuminate stalls after dusk"
    provider = "notice-editorial"
    install_catalogue(monkeypatch, provider, {subject: (1928, "Lisbon")})
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        task.content_item_id = None
        source = new_source(db, tenant, task.channel_id, provider, [subject], "Lisbon", editorial=True)
        configure(db, task, source, provider, [subject])
        run_cycle(db, task_id, tenant, now=clock[0] - timedelta(minutes=1))
        first = editorial_media.schedule_ready_draft(db, tenant_id=tenant, task_id=task_id, scheduled_for=due)
        target_id = first["publication_target_id"]
        assert editorial_media.schedule_ready_draft(db, tenant_id=tenant, task_id=task_id, scheduled_for=due) == {}
        row, = db.scalars(select(ReadyReleaseOutcomeOrm)).all()
        key, deadline = row.id, utc(row.deadline_at)
        target = db.get(PublicationTargetOrm, target_id)
        target.status, target.error_code = "unknown", "EXTERNAL_API_MAX_RESULT_UNCONFIRMED"
        db.commit()
    with monkeypatch.context() as hosted:
        _hosted(hosted)
        callbacks = []

        class Gateway:
            def __init__(self, *, timeout):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def post(self, url, *, headers, json):
                callbacks.append(json)
                return httpx.Response(200, json={"outcome_id": key, "state": "queued"})

        hosted.setattr(ready_release_tasks.httpx, "Client", Gateway)
        ready_release_tasks.process_ready_outcome.run(key)
        with SESSION_LOCAL() as db:
            assert buffer.status(db, tenant, task_id)["last_outcome"]["state"] == "recovering"
        assert not callbacks
        if final_status == "published":
            with SESSION_LOCAL() as db:
                target = db.get(PublicationTargetOrm, target_id)
                target.status, target.external_post_id, target.published_at = "published", "fake-max-post", deadline - timedelta(seconds=1)
                db.commit()
        clock[0] = deadline
        ready_release_tasks.process_ready_outcome.run(key)
        if final_status == "unknown":
            event, = callbacks
            assert (event["state"], event["stage"], event["reason"], event["action"]) == (
                "verification_required", "delivery", "READY_BUFFER_DELIVERY_UNCONFIRMED", "verify_existing_delivery")
            assert event["channels"][0]["id"] == channel
            with SESSION_LOCAL() as db:
                target = db.get(PublicationTargetOrm, target_id)
                target.status, target.external_post_id, target.published_at = "published", "fake-late-max-post", deadline
                db.commit()
        clock[0] += timedelta(minutes=2)
        ready_release_tasks.process_ready_outcome.run(key)
        assert len(callbacks) == (final_status == "unknown")
    with SESSION_LOCAL() as db:
        row = db.get(ReadyReleaseOutcomeOrm, key)
        assert row.state == ("delivered" if final_status == "published" else "verification_required")
        assert [target_id] == db.scalars(select(PublicationTargetOrm.id)).all()
        assert len(db.scalars(select(PublicationPlanOrm.id)).all()) == 1


def test_preparation_readback_is_visible_on_schedule_without_writing_an_outcome(
        ready_database, monkeypatch, clock):
    tenant, task_id, *_ = _editorial("max")
    provider, subject = "notice-preparing", "lamp makers light the city garden"
    install_catalogue(monkeypatch, provider, {subject: (1926, "Lisbon")})
    _hosted(monkeypatch)
    from postbridge.services import material_selections

    monkeypatch.setattr(material_selections, "_assert_actor", lambda task: None)
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        task.content_item_id = None
        source = new_source(db, tenant, task.channel_id, provider, [subject], "Lisbon", editorial=True)
        configure(db, task, source, provider, [subject], image=True)
        run_cycle(db, task_id, tenant, now=clock[0])
        job, = db.scalars(select(MediaGenerationJobOrm)).all()
        job.status, job.error_code = "running", UNKNOWN
        db.commit()
        release, = db.scalars(select(ReadyReleaseOrm)).all()
        view = buffer.status(db, tenant, task_id)
        assert view["current_recovery"] == {"release_id": release.id, "state": "recovering",
            "stage": "production", "reason": UNKNOWN, "action": "verify_existing_request"}
        assert "last_outcome" not in view


def test_video_notice_respects_disabled_schedule_email(ready_database, monkeypatch, clock):
    tenant, task_id, *_ = _editorial("max")
    provider, subject = "notice-opt-out", "mail carriers sort parcels for morning delivery"
    install_catalogue(monkeypatch, provider, {subject: (1910, "Paris")})
    _hosted(monkeypatch)

    def unexpected(*args, **kwargs):
        pytest.fail("The schedule opted out of video email")

    monkeypatch.setattr(ready_release_tasks.httpx, "Client", unexpected)
    with SESSION_LOCAL() as db:
        task = db.get(AgentTaskOrm, task_id)
        source = new_source(db, tenant, task.channel_id, provider, [subject], "Paris")
        configure_video(db, task, source)
        config = json.loads(task.task_config_json)
        task.task_config_json = json.dumps({**config, "notify": False})
        task.next_run_at = clock[0]
        db.flush()
        configure(db, task, source, provider, [subject])
        enqueue_video_agent_run(db, tenant_id=tenant, task_id=task_id, scheduled=True, now=clock[0])
        db.commit()
        row, = db.scalars(select(ReadyReleaseOutcomeOrm)).all()
        key, deadline = row.id, utc(row.deadline_at)
    clock[0] = deadline
    ready_release_tasks.process_ready_outcome.run(key)
    with SESSION_LOCAL() as db:
        row = db.get(ReadyReleaseOutcomeOrm, key)
        assert row.state == "missed" and row.notice_state is None and row.next_check_at is None
