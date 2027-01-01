"""Coalesce archive search and reserve a verified selection for one consumer."""

from datetime import UTC, datetime, timedelta
import json

import httpx
from sqlalchemy import select

from postbridge.config import get_settings
from postbridge.integrations.material_mcp import is_mcp
from postbridge.models.domain import AgentRunOrm, MaterialSelectionOrm, MaterialSelectionUseOrm
from postbridge.models.ready_release import ReadyReleaseBufferOrm, ReadyReleaseOrm
from postbridge.services.topic_novelty import TopicHistory, lock_channel, selection_topic

SOURCE_PENDING = "MATERIAL_SOURCE_PENDING"


class StockMiss(Exception):
    """Release the selection lock before an external probe."""


def source_pending(db, source, now):
    """Let an already queued or imminent source occurrence produce the stock."""
    from postbridge.services.material_mcp_context import OCCURRENCE_MS
    from postbridge.services.material_selections import SOURCE_GRAPH, _utc

    if source.next_run_at and _utc(source.next_run_at) <= now + timedelta(milliseconds=OCCURRENCE_MS):
        return True
    return bool(db.scalar(select(AgentRunOrm.id).where(
        AgentRunOrm.tenant_id == source.tenant_id, AgentRunOrm.agent_task_id == source.id,
        AgentRunOrm.graph_name == SOURCE_GRAPH, AgentRunOrm.status == "queued",
    ).limit(1)))


def active_refill(db, source, stamp, *, except_task=None):
    """Check under the source-row lock, which guards opening an MCP worker lease."""
    states = db.scalars(select(ReadyReleaseBufferOrm).where(
        ReadyReleaseBufferOrm.tenant_id == source.tenant_id,
        ReadyReleaseBufferOrm.channel_id == source.channel_id,
        ReadyReleaseBufferOrm.active.is_(True),
        ReadyReleaseBufferOrm.material_refill["source_task_id"].as_string() == source.id,
    ))
    for row in states:
        state = row.material_refill or {}
        if (row.task_id != except_task and state.get("status") == "active"
                and state.get("policy_epoch") == row.policy_epoch
                and state.get("occurrence_expires_at_ms", 0) > stamp):
            return True
    return False


def source_authorizes_stock(source, snapshot):
    """Revalidate the actor and, for MCP, the stored descriptor without reading material."""
    from postbridge.services.material_selections import _assert_actor

    if not is_mcp(snapshot["provider"]):
        _assert_actor(source)
        return True
    settings = get_settings()
    if settings.postbridge_app_mode != "saas" or not settings.saas_base_url or not settings.status_event_webhook_token:
        return False
    config = json.loads(source.task_config_json)["materials"]["source"]
    descriptor = (config.get("mcp_sources") or {}).get(snapshot["provider"])
    if not descriptor:
        return False
    with httpx.Client(timeout=10) as client:
        response = client.post(f"{settings.saas_base_url.rstrip('/')}/internal/agent/authorize-material-run",
            headers={"X-Core-Event-Token": settings.status_event_webhook_token},
            json={"tenant_id": source.tenant_id, "actor_id": source.created_by,
                  "stock_source": {"source_id": snapshot["provider"], "source_descriptor": descriptor}})
    if response.status_code != 200:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("authorized") is True and payload.get("source_authorized") is True


def _evidence_matches(db, row, source, consumer_buffer, probe, revision, image_only, used):
    from postbridge.services.material_selections import _utc

    from postbridge.services.verified_materials import has_retired_object

    snapshot = row.snapshot
    if has_retired_object(snapshot):
        return False
    frames = snapshot["frames"]
    if (row.id in used or snapshot["source_revision"] != revision or snapshot["provider"] != probe.source_id
            or not frames or (image_only and len(frames) != 1)):
        return False
    reservation = snapshot.get("buffer_search")
    if reservation:
        return (reservation.get("task_id") == consumer_buffer.task_id and reservation.get("query") == probe.query
                and snapshot.get("topic_novelty", {}).get("policy_epoch") == consumer_buffer.policy_epoch)
    origin = snapshot.get("source_search") or {}
    run = db.get(AgentRunOrm, row.id)
    return (origin == {"query": probe.query, "actor_id": source.created_by} and run
            and run.trigger_type == "scheduled" and run.completed_at and source.last_run_at
            and _utc(run.completed_at) >= _utc(source.last_run_at))


def reserve_existing(db, source, consumer_buffer, probes, *, revision, image_only, used=(), blocked=None):
    """Use the source/channel locks plus a durable owner before the producer can claim."""
    from postbridge.services.material_selections import _ready
    from postbridge.services.ready_release_buffer import _media_available

    rows = db.scalars(_ready(db, source.tenant_id, source.id)
        .order_by(AgentRunOrm.completed_at.desc(), MaterialSelectionOrm.id)).all()
    for probe in probes:
        for item in rows:
            if not _evidence_matches(db, item, source, consumer_buffer, probe, revision, image_only, used):
                continue
            snapshot = item.snapshot
            if (snapshot.get("source_search") and not source_authorizes_stock(source, snapshot)
                    or not _media_available(db, source, [frame["asset_id"] for frame in snapshot["frames"]])):
                continue
            try:
                with db.begin_nested():
                    lock_channel(db, source.tenant_id, source.channel_id)
                    db.refresh(item)
                    if not _evidence_matches(db, item, source, consumer_buffer, probe, revision, image_only, used):
                        raise StockMiss
                    if (db.scalar(select(MaterialSelectionUseOrm.run_id).where(
                            MaterialSelectionUseOrm.selection_id == item.id).limit(1))
                            or db.scalar(select(ReadyReleaseOrm.id).join(ReadyReleaseBufferOrm).where(
                                ReadyReleaseBufferOrm.tenant_id == source.tenant_id,
                                ReadyReleaseOrm.material["evidence_id"].as_string() == item.id).limit(1))):
                        raise StockMiss
                    decision = TopicHistory(db, source.tenant_id, source.channel_id, exclude_selection=item.id).compare(
                        selection_topic(item.snapshot))
                    if decision["decision"] != "fresh":
                        if blocked is not None:
                            blocked.append(decision)
                        raise StockMiss
                    item.snapshot = {**item.snapshot, "buffer_search": {"task_id": consumer_buffer.task_id, "query": probe.query},
                                     "topic_novelty": {**decision, "channel_id": source.channel_id,
                                                       "policy_epoch": consumer_buffer.policy_epoch}}
                    db.flush()
                    return probe, item.snapshot
            except StockMiss:
                continue
    return None
