"""Ready material coalescing for separate source and video schedules."""

from datetime import UTC, datetime, timedelta
import json
from zoneinfo import ZoneInfo
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from postbridge.models.domain import AgentRunOrm, AgentTaskOrm, MaterialSelectionOrm, PublicationTargetOrm, VideoProductionJobOrm
from postbridge.models.ready_release import ReadyReleaseBufferOrm, ReadyReleaseOrm
from postbridge.services import material_selections as materials
from postbridge.services import ready_release_buffer as buffer
from postbridge.services.material_mcp_context import dispatch_ticket
from postbridge.services.ready_release_refill import configured_source, run_cycle
from postbridge.services.video_auto_publication import schedule_bridges
from postbridge.services.video_schedules import next_production_at, validate_template
from postbridge.workers import video_tasks
from tests.test_material_mcp_scheduling import Bridge, _source, hosted  # noqa: F401
from tests.test_material_selections import setup_catalogue, task, video_config
from tests.test_video_autopilot import auto  # noqa: F401
from tests.test_video_bridges import video_bridge
from tests.test_video_post_drafts import ready  # noqa: F401
from tests.test_video_publication import publication  # noqa: F401
from tests.test_video_studio import error, state  # noqa: F401


class StockBridge(Bridge):
    stock_checks = None
    stock_authorized = True

    def exchange(self, request):
        body = json.loads(request.content)
        if request.url.path.endswith("/authorize-material-run") and "stock_source" in body:
            if self.stock_checks is None:
                self.stock_checks = []
            self.stock_checks.append(body)
            assert body["stock_source"]["source_id"] == self.example["readback"]["source_id"]
            assert body["stock_source"]["source_descriptor"] == self.example["context_response"]["source_descriptor"]
            if self.stock_authorized is None:
                return httpx.Response(200, json={"authorized": True})
            if not self.stock_authorized:
                return httpx.Response(403)
            return httpx.Response(200, json={"authorized": True, "source_authorized": True})
        return super().exchange(request)


@pytest.mark.parametrize("case", ["reuse", "queued", "consumed", "policy_changed"])
@pytest.mark.parametrize(("with_mcp", "source_cron", "consumer_cron", "langs", "limit", "next_date", "expected_source_hour",
                          "expected_open_hour", "expected_public_hour"), [
    (True, "30 16 * * *", "0 18 * * *", ("ru", "en"), 200_000, 22, 16.5, 17, 18),
    (False, "0 15 * * 3,6", "0 17 * * 3,6", ("en",), 550_000, 23, 15, 16, 17),
])
def test_separate_schedules_share_a_verified_selection(
    publication, hosted, monkeypatch, with_mcp, source_cron, consumer_cron, langs, limit, next_date,
    expected_source_hour, expected_open_hour, expected_public_hour, case,
):
    db, tenant, _, _, channels = publication
    before_jobs = set(db.scalars(select(VideoProductionJobOrm.id).where(VideoProductionJobOrm.tenant_id == tenant)))
    before_targets = set(db.scalars(select(PublicationTargetOrm.id).where(PublicationTargetOrm.tenant_id == tenant)))
    timezone = "Asia/Novosibirsk"
    monkeypatch.setenv("VIDEO_AI_ENABLED", "1")
    monkeypatch.setenv("VIDEO_SPEECH_ENABLED", "1")
    monkeypatch.setenv("AI_GATEWAY_BASE_URL", "https://gateway.fixture.test")
    monkeypatch.setenv("AI_GATEWAY_DEFAULT_MODEL", "fixture-text")
    bridges = [video_bridge(db, tenant, channel) for channel in channels[:len(langs)]]
    channel = bridges[0].source_channel_id
    for bridge in bridges[1:]:
        bridge.source_channel_id = channel
    db.commit()
    transport = StockBridge(monkeypatch, video_tasks.SESSION_LOCAL, "archive")
    if with_mcp:
        source, provider = _source(db, tenant, channel, "archive")
        catalogue = None
        query = "published holdings"
    else:
        provider, query = "wikimedia_commons", "municipal insects"
        catalogue = setup_catalogue(monkeypatch, provider, {query: (1934, "Example City")})
        source = task(db, tenant, channel, config={"materials": {"request_key": str(uuid4()), "source": {
            "providers": [provider], "places": ["Example City"], "year_from": 1900, "year_to": 1940,
            "min_frames": 1, "max_frames": 3, "queries": [query],
        }}})
    source.schedule_cron, source.timezone = source_cron, timezone
    source.created_by = "source-owner"
    cron_routes = schedule_bridges(db, tenant, channel)["items"]
    consent = {"confirmed": True, "caption": "Previously reviewed caption", "bridge_ids": [item.id for item in bridges],
               "expected_bridges": {item["id"]: item["settings_hash"] for item in cron_routes},
               "language_bridge_ids": {language: [bridge.id] for language, bridge in zip(langs, bridges, strict=True)}}
    monthly_limit = 1_800_000 if with_mcp else 600_000
    template = video_config(source, language=langs[0], max_units_per_run=limit, max_units_per_month=monthly_limit,
        auto_publication=consent, variants=[{"language": lang} for lang in langs[1:]])
    consumer = task(db, tenant, channel, mode="video_autopilot", cron=consumer_cron, config=template)
    consumer.created_by, consumer.timezone = "consumer-owner", timezone
    settings = buffer.ReadyBufferSettings(horizon=2, max_attempts=1,
        sources=[{"source_id": provider, "query": query}], material_source_task_id=source.id)
    with error("READY_BUFFER_VIDEO_CONSENT_REQUIRED"):
        buffer.configure_by_owner(db, tenant, consumer.id, "consumer-owner", settings)
    original = validate_template(template, consumer.goal_text)
    midnight = datetime(2026, 12, next_date, tzinfo=ZoneInfo(timezone))
    public_slot = next_production_at(consumer_cron, timezone, original, base=midnight)
    assert public_slot == midnight + timedelta(hours=expected_public_hour)
    template["production_lead_minutes"] = 60
    consumer.task_config_json = json.dumps(template)
    resolved = validate_template(template, consumer.goal_text)
    start = next_production_at(consumer_cron, timezone, resolved, base=midnight)
    next_source = next_production_at(source_cron, timezone, original, base=midnight)
    assert next_source == midnight + timedelta(hours=expected_source_hour)
    assert start == midnight + timedelta(hours=expected_open_hour)
    assert start + timedelta(minutes=60) == public_slot
    assert resolved.auto_publication.bridge_ids == consent["bridge_ids"]
    assert (resolved.max_units_per_run, resolved.max_units_per_month) == (limit, monthly_limit)
    assert [resolved.video.language, *(variant.language for variant in resolved.variants)] == list(langs)
    expected = configured_source(db, consumer, settings)
    assert expected[0].id == source.id and consumer.id != source.id
    with error("READY_BUFFER_CONSENT_REQUIRED"):
        buffer.configure_by_owner(db, tenant, consumer.id, "source-owner", settings)
    status = buffer.configure_by_owner(db, tenant, consumer.id, "consumer-owner", settings)
    assert status["horizon"] == 2 and status["issues_ready"] == status["materials_ready"] == 0

    # Both jobs are due in this synthetic instant; opening one does not cancel the other.
    now = datetime.now(UTC).replace(microsecond=0)
    source.next_run_at = now
    consumer.next_run_at = now + timedelta(hours=1)
    source_run = materials.enqueue(db, source.id, tenant, scheduled=True, now=now)
    assert source_run is not None and source_run.status == "queued"
    next_source_after_enqueue = source.next_run_at
    dispatch = dispatch_ticket(db, tenant, consumer.id, now)
    assert dispatch[:2] == (consumer.id, tenant) and len(dispatch) == (3 if with_mcp else 2)
    source_id, consumer_id, occurrence = source.id, consumer.id, source_run.id
    db.commit()
    def calls():
        return len(transport.probes) if with_mcp else len(catalogue.queries)

    def refill_once(args, *, at=now):
        run_cycle(db, consumer_id, tenant, now=at, refill_ticket_id=args[2] if with_mcp else None)
        db.commit()
        db.expire_all()

    if case == "queued":
        refill_once(dispatch)
        assert calls() == 0
        assert buffer.status(db, tenant, consumer_id, include_outcome=False)["last_shortage"]["code"] == (
            "MATERIAL_SOURCE_PENDING"
        )
    materials.process(db, occurrence)
    db.expire_all()
    ordinary = db.get(MaterialSelectionOrm, occurrence)
    assert ordinary is not None and "buffer_search" not in ordinary.snapshot
    assert ordinary.snapshot["source_search"] == {"query": query, "actor_id": "source-owner"}
    source_cron_network = calls()
    assert source_cron_network > 0
    assert db.get(AgentRunOrm, occurrence).status == "completed"

    if case == "consumed":
        source = db.get(AgentTaskOrm, source_id)
        plain = task(db, tenant, channel, config={"materials": {"request_key": str(uuid4()),
            "draft": {"source_task_id": source_id, "language": "en"}}})
        plain_run = materials.enqueue(db, plain.id, tenant)
        db.commit()
        assert json.loads(plain_run.trace_json)["material_selection"]["version"] == occurrence
    if case == "policy_changed":
        source = db.get(AgentTaskOrm, source_id)
        config = json.loads(source.task_config_json)
        config["materials"]["source"]["max_frames"] += 1
        source.task_config_json = json.dumps(config)
        db.commit()

    if case == "queued":
        ready = db.get(ReadyReleaseBufferOrm, consumer_id)
        at = datetime.now(UTC)
        ready.next_refill_at = at - timedelta(seconds=1)
        db.commit()
        dispatch = dispatch_ticket(db, tenant, consumer_id, at)
        db.commit()
        refill_once(dispatch, at=at)
    else:
        refill_once(dispatch)

    assert db.get(AgentTaskOrm, source_id).next_run_at.replace(tzinfo=UTC) == next_source_after_enqueue
    items = db.scalars(select(ReadyReleaseOrm).where(ReadyReleaseOrm.task_id == consumer_id)).all()
    if case in {"reuse", "queued"}:
        assert calls() == source_cron_network
        item, = items
        assert item.material["evidence_id"] == occurrence
        assert db.get(MaterialSelectionOrm, occurrence).snapshot["buffer_search"]["task_id"] == consumer_id
        if with_mcp:
            assert transport.stock_checks[0]["actor_id"] == "source-owner"
            assert {ctx["source_actor_id"] for _, _, ctx in transport.probes} == {"source-owner"}
            assert "consumer-owner" in transport.membership
            refill_once(dispatch)  # Same ticket never performs another search or bind.
        else:
            refill_once(dispatch)  # The live refill delay still applies.
        assert calls() == source_cron_network
        assert len(db.scalars(select(ReadyReleaseOrm).where(ReadyReleaseOrm.task_id == consumer_id)).all()) == 1

        # A second ordinary consumer cannot take a selection already adopted by the buffer.
        plain = task(db, tenant, channel, config={"materials": {"request_key": str(uuid4()),
            "draft": {"source_task_id": source_id, "language": "en"}}})
        plain_run = materials.enqueue(db, plain.id, tenant)
        assert plain_run.error_code == "MATERIAL_NOT_READY"
        db.rollback()
    else:
        assert calls() > source_cron_network
        assert all(item.material["evidence_id"] != occurrence for item in items)
    assert set(db.scalars(select(VideoProductionJobOrm.id).where(VideoProductionJobOrm.tenant_id == tenant))) == before_jobs
    assert set(db.scalars(select(PublicationTargetOrm.id).where(PublicationTargetOrm.tenant_id == tenant))) == before_targets
