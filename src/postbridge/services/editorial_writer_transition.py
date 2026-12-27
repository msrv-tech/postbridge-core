"""One in-place scheduled writer transition on an already reviewed bridge."""

from datetime import UTC, datetime, timedelta
import json

import httpx
from sqlalchemy import or_, select

from postbridge.agent.storage import _load_json
from postbridge.domain.errors import ValidationError
from postbridge.models.domain import AgentRunOrm, AgentRunStepOrm, AgentTaskOrm, BridgeOrm, PublicationPlanOrm, PublicationTargetOrm
from postbridge.models.ready_release import ReadyReleaseBufferOrm
from postbridge.services import editorial_media, editorial_photo
from postbridge.services.material_selections import _assert_actor
from postbridge.services.video_publication import fingerprint
from postbridge.services.video_schedules import utc

RECEIPT = "writer_transition"
_PHOTO = "editorial_photo"


def _route_bridges(db, tenant, channel, bridge_id, *, lock=False):
    selected = db.get(BridgeOrm, bridge_id, populate_existing=True) if bridge_id else None
    if not selected or (selected.tenant_id, selected.source_channel_id) != (tenant, channel):
        return ()
    stmt = select(BridgeOrm.id).where(BridgeOrm.tenant_id == tenant, BridgeOrm.source_channel_id == channel,
        BridgeOrm.target_channel_id == selected.target_channel_id).order_by(BridgeOrm.id)
    return tuple(db.scalars(stmt.with_for_update() if lock else stmt))


def configured_bridge(config):
    route = config.get(_PHOTO) or config.get(editorial_media.STRATEGY)
    return route.get("bridge_id") if isinstance(route, dict) else None


def _candidates(db, task, bridge_id, *, lock=False):
    bridges = _route_bridges(db, task.tenant_id, task.channel_id, bridge_id, lock=lock)
    if not bridges:
        return []
    stmt = select(AgentTaskOrm).where(AgentTaskOrm.tenant_id == task.tenant_id,
        AgentTaskOrm.channel_id == task.channel_id, AgentTaskOrm.schedule_cron.is_not(None),
        AgentTaskOrm.status.in_(("active", "paused"))).order_by(AgentTaskOrm.id)
    if lock:
        stmt = stmt.with_for_update()
    rows = db.scalars(stmt.execution_options(populate_existing=True)).all()
    return [row for row in rows if configured_bridge(_load_json(row.task_config_json)) in bridges]


def _photo(task):
    return _load_json(task.task_config_json).get(_PHOTO) if task else None


def _revision(task, rows):
    return fingerprint([task.id, task.tenant_id, task.channel_id,
        [(row.id, row.created_by, row.status, utc(row.next_run_at).isoformat() if row.next_run_at else None,
          utc(row.last_run_at).isoformat() if row.last_run_at else None, row.schedule_cron, row.timezone,
          row.mode, row.autonomy_mode, row.max_candidates_per_run, row.goal_text, row.editorial_instructions,
          row.task_config_json) for row in rows]])


def source(db, task):
    photo = _photo(task)
    if not photo or task.status != "active" or not task.next_run_at or not isinstance(photo, dict):
        return None
    rows = _candidates(db, task, photo.get("bridge_id"))
    if not rows:
        return None
    return {"expected_revision": _revision(task, rows), "expected_next_slot": utc(task.next_run_at).isoformat(),
            "paused_predecessors": [row.id for row in rows if row.status == "paused"]}


def _has_unresolved_work(db, task, lineage, target):
    runs = select(AgentRunOrm.id).where(AgentRunOrm.tenant_id == task.tenant_id, AgentRunOrm.agent_task_id.in_(lineage))
    if db.scalar(runs.where(AgentRunOrm.status.in_(("queued", "running"))).limit(1)):
        return True
    if db.scalar(select(AgentRunStepOrm.id).where(
            AgentRunStepOrm.tenant_id == task.tenant_id, AgentRunStepOrm.agent_run_id.in_(runs), or_(
                (AgentRunStepOrm.step_name == "sdk_provider_call")
                & AgentRunStepOrm.status.in_(("pending", "warning")),
                (AgentRunStepOrm.step_name == "editorial_album_topic_index") & (AgentRunStepOrm.status == "pending"),
            )).limit(1)):
        return True
    return bool(db.scalar(select(PublicationTargetOrm.id).join(PublicationPlanOrm).where(
        PublicationTargetOrm.tenant_id == task.tenant_id, PublicationTargetOrm.channel_id == target.id,
        PublicationPlanOrm.tenant_id == task.tenant_id,
        PublicationPlanOrm.strategy.in_((editorial_photo.PHOTO_STRATEGY, editorial_media.STRATEGY)),
        PublicationTargetOrm.status.in_(("pending", "processing", "publishing", "unknown")),
    ).limit(1)))


def ensure_resumable(db, task):
    buffers = db.scalars(select(ReadyReleaseBufferOrm).where(ReadyReleaseBufferOrm.tenant_id == task.tenant_id,
        ReadyReleaseBufferOrm.channel_id == task.channel_id).execution_options(populate_existing=True)).all()
    if any(task.id in row.settings.get(RECEIPT, {}).get("paused_predecessors", ()) for row in buffers):
        raise ValidationError("VALIDATION_RETIRED_EDITORIAL_WRITER", "This schedule has been replaced on its existing bridge")


def ensure_new_writer(db, tenant, channel, cron, timezone, config):
    bridge_id = configured_bridge(config)
    if not cron or not bridge_id:
        return
    bridges = _route_bridges(db, tenant, channel, bridge_id, lock=True)
    if not bridges:
        return
    existing = db.scalars(select(ReadyReleaseBufferOrm).join(
        AgentTaskOrm, AgentTaskOrm.id == ReadyReleaseBufferOrm.task_id).where(
            ReadyReleaseBufferOrm.tenant_id == tenant, ReadyReleaseBufferOrm.channel_id == channel,
            AgentTaskOrm.status != "archived", AgentTaskOrm.schedule_cron == cron,
            AgentTaskOrm.timezone == timezone,
        ).execution_options(populate_existing=True))
    if any(row.settings.get(RECEIPT, {}).get("bridge_id") in bridges for row in existing):
        raise ValidationError("VALIDATION_RETIRED_EDITORIAL_WRITER", "This bridge already has a reviewed scheduled writer")


def apply(db, tenant, task_id, actor, settings):
    from postbridge.services import prepared_editorial_stock as stock, ready_release_buffer as buffer

    change = settings.album_transition
    managed = settings.managed_output
    approval = managed.producer.standing_approval if managed and managed.producer else None
    if (approval is None or len(approval.file_sha256) != 2 or approval.scheduled_for != change.expected_next_slot
            or settings.transition or settings.expected_fiction_review_hash):
        raise buffer._error("CONSENT_REQUIRED", "Confirm the exact producer output for the next occurrence")
    task = buffer._task(db, tenant, task_id, lock=False)
    photo = _photo(task)
    if task.created_by != actor:
        raise buffer._error("CONSENT_REQUIRED", "The current schedule owner is required")
    if not photo or not isinstance(photo, dict):
        raise buffer._error("TRANSITION_CHANGED", "Reload the current scheduled writer")
    try:
        _assert_actor(task)
    except httpx.HTTPError:
        raise ValidationError("MATERIAL_AUTH_SERVICE_UNAVAILABLE", "Workspace access could not be verified") from None
    related = _candidates(db, task, photo.get("bridge_id"), lock=True)
    task = next((row for row in related if row.id == task_id), None)
    if (not task or _photo(task) != photo or task.created_by != actor
            or task.status != "active" or not task.next_run_at
            or utc(task.next_run_at) != change.expected_next_slot
            or _revision(task, related) != change.expected_revision
            or db.get(ReadyReleaseBufferOrm, task.id, populate_existing=True) is not None):
        raise buffer._error("TRANSITION_CHANGED", "Reload the current scheduled writer and its next occurrence")
    predecessors = [row for row in related if row.id != task.id]
    if (len(change.paused_predecessors) != len(predecessors)
            or any(row.status != "paused" or row.created_by != actor for row in predecessors)
            or set(map(str, change.paused_predecessors)) != {row.id for row in predecessors}):
        raise buffer._error("TRANSITION_NOT_DRAINED", "Confirm the single active writer and all paused predecessors")

    now = datetime.now(UTC)
    if now >= change.expected_next_slot - timedelta(minutes=settings.lead_minutes):
        raise buffer._error("TRANSITION_CHANGED", "Switch writers before the next preparation window")
    policy = editorial_photo.EditorialPhotoPolicy.model_validate(photo)
    target = editorial_photo.selected_bridge(db, tenant, task.channel_id, policy, actor)
    if _has_unresolved_work(db, task, [row.id for row in related], target):
        raise buffer._error("TRANSITION_NOT_DRAINED", "Resolve pending or unknown work on the original writer")

    with db.begin_nested():
        config = _load_json(task.task_config_json)
        config.pop(_PHOTO)
        config.update({stock.INTENT: True, "search_image_mode": "generate", editorial_media.STRATEGY: {
            "confirmed": True, "bridge_id": policy.bridge_id, "target_channel_id": target.id,
            "target_external_id": target.external_id, "settings_hash": policy.settings_hash,
        }})
        task.max_candidates_per_run = 1
        task.task_config_json = json.dumps(config, ensure_ascii=False)
        stock.validate_schedule(db, task, managed_output=managed, actor_verified=True)
        db.flush()
        buffer.configure(db, tenant, task_id, settings)
        row = buffer._buffer(db, task)
        row.settings = {**row.settings, RECEIPT: {
            "expected_revision": change.expected_revision, "scheduled_for": utc(change.expected_next_slot).isoformat(),
            "paused_predecessors": [item.id for item in predecessors], "bridge_id": policy.bridge_id,
        }}
        db.flush()
    return buffer.status(db, tenant, task_id)
