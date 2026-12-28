"""Keep the accepted writer receipt and fence replaced schedules."""
from sqlalchemy import select

from postbridge.domain.errors import ValidationError
from postbridge.models.domain import AgentTaskOrm, BridgeOrm
from postbridge.models.ready_release import ReadyReleaseBufferOrm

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
    route = config.get("editorial_media")
    return route.get("bridge_id") if isinstance(route, dict) else None


def require_current_writer(config):
    if _PHOTO in config:
        raise ValidationError("VALIDATION_RETIRED_EDITORIAL_ALBUM", "Choose the reviewed managed editorial output")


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
