"""Recover one positively identified, unstarted, future YouTube target."""

from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from postbridge.config import get_settings
from postbridge.domain.errors import PostbridgeError
from postbridge.integrations.platform_policy import assert_platform_enabled
from postbridge.models.domain import (
    BridgeOrm, ChannelOrm, PublicationPlanOrm, PublicationTargetOrm,
    VideoDeliveryStateOrm, VideoPublicationApprovalOrm, VideoTargetRecoveryOrm,
)
from postbridge.services.video_bridges import context_for
from postbridge.services.video_delivery_time import DELIVERY_GRACE, DeliveryTiming, now_utc, timing_value, utc
from postbridge.services.video_media import video_error
from postbridge.services.video_provenance import require_approval_origin
from postbridge.services.video_publication import (
    _post, _slug, _snapshot, approval_for_content, assert_destination_credentials, fingerprint,
)

Scope = Annotated[str, Field(strict=True, min_length=1, max_length=64)]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Key = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:-]{8,128}$")]


class RecoveryEvidence(DeliveryTiming):
    """Server-owned historical receipt verified by the Hosted admission service."""

    reference: Annotated[str, Field(strict=True, min_length=1, max_length=128)]
    sha256: Digest
    approval_id: UUID
    plan_id: UUID
    source_snapshot_hash: Digest
    historical_bridge_id: Scope
    historical_bridge_settings_hash: Digest
    historical_options_hash: Digest
    historical_channel_id: UUID
    historical_external_channel_id: Annotated[str, Field(pattern=r"^UC[A-Za-z0-9_-]{22}$")]
    source_channel_id: UUID
    historical_target_id: UUID
    expected_schedule_version: Annotated[int, Field(strict=True, ge=1, le=1)]
    publish_at: AwareDatetime
    timezone: Annotated[str, Field(min_length=1, max_length=64)]
    last_pending_at: AwareDatetime
    absent_at: AwareDatetime
    disposition: Literal["pending_without_attempt"]

    @model_validator(mode="after")
    def before_original_delivery(self):
        if not self.last_pending_at < self.absent_at < self.publish_at:
            raise ValueError("Confirm the old pending and absent states before the original delivery")
        return self


class RecoveryPreview(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    actor_user_id: Scope
    workspace_id: Scope
    bridge_id: Scope
    expected_bridge_settings_hash: Digest
    evidence: RecoveryEvidence


class RecoverTarget(RecoveryPreview):
    expected_recovery_digest: Digest


def _conflict(message):
    return video_error("VIDEO_RECOVERY_CONFLICT", message)


@dataclass(frozen=True)
class RecoveryPlan:
    approval: VideoPublicationApprovalOrm
    plan: PublicationPlanOrm
    channel: ChannelOrm
    destination: dict
    preview: dict


def _load_approval(db: Session, tenant, content_id, payload, *, lock):
    post, draft = _post(db, tenant, content_id, lock=lock)
    approval = approval_for_content(db, post.id)
    witness = payload.evidence
    if (approval is None or approval.tenant_id != tenant or approval.id != str(witness.approval_id)
            or approval.publication_plan_id != str(witness.plan_id) or approval.post_draft_id != draft.id):
        raise _conflict("The original approval or publication plan changed")
    if lock:
        db.refresh(approval, with_for_update=True)
    return post, draft, approval


def _new_plan(db: Session, tenant, post, draft, approval, payload, *, lock):
    witness = payload.evidence
    if get_settings().postbridge_app_mode != "saas" or not get_settings().video_publication_enabled:
        raise _conflict("Hosted video delivery is disabled")
    assert_platform_enabled("youtube")
    if approval.auto_agent_run_id is not None:
        raise _conflict("Only a directly reviewed video can restore its destination")
    require_approval_origin(db, tenant, draft, run_id=None, release_id=None)

    plan = db.get(PublicationPlanOrm, approval.publication_plan_id, populate_existing=True, with_for_update=lock)
    due = witness.publish_at
    now = now_utc()
    original_timing = timing_value(witness)
    history = approval.schedule_history or []
    if (not plan or plan.tenant_id != tenant or plan.content_item_id != post.id or plan.status != "scheduled"
            or post.status != "draft" or plan.publish_at is None or utc(plan.publish_at) != due or due <= now
            or witness.absent_at > now or utc(approval.created_at) > witness.last_pending_at
            or plan.timezone != witness.timezone or approval.schedule_version != witness.expected_schedule_version
            or approval.initial_timing != original_timing or len(history) != 1
            or any(history[0].get(k) != v for k, v in original_timing.items()) or history[0].get("version") != 1
            or not approval.deadline_at or utc(approval.deadline_at) != due + DELIVERY_GRACE):
        raise _conflict("The original approved slot changed or is no longer in the future")

    source = {key: value for key, value in approval.snapshot.items() if key != "destinations"}
    if (fingerprint(source) != witness.source_snapshot_hash or _snapshot(db, post, draft) != source
            or approval.snapshot.get("destinations") != {}):
        raise _conflict("The approved post, MP4 or destination set changed")
    old_target = str(witness.historical_target_id)
    plan_targets = select(PublicationTargetOrm.id).where(PublicationTargetOrm.publication_plan_id == plan.id)
    if (db.scalar(plan_targets.limit(1)) is not None or db.get(PublicationTargetOrm, old_target) is not None
            or db.get(VideoDeliveryStateOrm, old_target) is not None
            or db.get(ChannelOrm, str(witness.historical_channel_id)) is not None
            or db.get(BridgeOrm, witness.historical_bridge_id) is not None):
        raise _conflict("An old target, checkpoint or connection still exists")

    channel_query = select(ChannelOrm).where(
        ChannelOrm.tenant_id == tenant, ChannelOrm.kind == "destination", ChannelOrm.status == "connected",
        ChannelOrm.platform == "youtube", ChannelOrm.external_id == witness.historical_external_channel_id,
    ).order_by(ChannelOrm.id).limit(2).execution_options(populate_existing=True)
    channels = db.scalars(channel_query.with_for_update() if lock else channel_query).all()
    if len(channels) != 1:
        raise _conflict("The original YouTube channel is disconnected or ambiguous")
    channel, = channels
    if _slug(channel).removeprefix("youtube/") != witness.historical_external_channel_id:
        raise _conflict("The publishing route does not match the original YouTube channel")

    bridge_query = select(BridgeOrm).where(
        BridgeOrm.tenant_id == tenant, BridgeOrm.source_channel_id == str(witness.source_channel_id),
        BridgeOrm.target_channel_id == channel.id, BridgeOrm.mode == "live_sync", BridgeOrm.status == "active",
    ).order_by(BridgeOrm.id).limit(2).execution_options(populate_existing=True)
    bridges = db.scalars(bridge_query.with_for_update() if lock else bridge_query).all()
    if len(bridges) != 1 or bridges[0].id != payload.bridge_id or bridges[0].saas_user_id != payload.actor_user_id:
        raise _conflict("The owner must review the only active bridge for this connection")
    bridge, = bridges
    source_channel = db.get(ChannelOrm, bridge.source_channel_id, populate_existing=True)
    if not source_channel or source_channel.external_id != f"pb/{payload.workspace_id}":
        raise _conflict("The Postbridge source belongs to a different workspace")
    try:
        _, options, binding = context_for(db, tenant, bridge, post)
        assert_destination_credentials(db, tenant, channel, active_only=True)
    except PostbridgeError as exc:
        raise _conflict("The approved bridge or active YouTube grant is unavailable") from exc
    if (binding["settings_hash"] != payload.expected_bridge_settings_hash
            or binding["settings_hash"] != witness.historical_bridge_settings_hash
            or fingerprint(options) != witness.historical_options_hash):
        raise _conflict("The new bridge settings differ from the original approval")
    destination = {
        "slug": _slug(channel), "platform": "youtube", "title": channel.title,
        "options": options, "bridge": binding,
    }
    preview = {
        "state": "ready", "approval_id": approval.id, "plan_id": plan.id, "content_id": post.id,
        "bridge_id": bridge.id, "publish_at": due.isoformat(), "timezone": plan.timezone,
        "source_snapshot_hash": witness.source_snapshot_hash,
        "recovery_digest": fingerprint([tenant, post.id, payload.model_dump(mode="json",
            exclude={"expected_recovery_digest"}), channel.id, options, binding]),
    }
    return RecoveryPlan(approval, plan, channel, destination, preview)


def requires_active_recovered_grant(db: Session, approval, target):
    """Keep the original delivery path, with the reviewed owner and active grant."""
    if target.platform != "youtube":
        return False
    row = db.get(VideoTargetRecoveryOrm, approval.id)
    if row is None:
        return False
    if row.receipt["target_id"] != target.id:
        raise _conflict("This target does not match the reviewed recovery")
    bridge = db.get(BridgeOrm, row.receipt["bridge_id"], populate_existing=True)
    if not bridge or bridge.saas_user_id != row.actor_user_id or bridge.tenant_id != target.tenant_id:
        raise _conflict("The reviewed owner no longer controls the recovered bridge")
    return True


def preview_recovery(db: Session, tenant, content_id, payload: RecoveryPreview):
    post, draft, approval = _load_approval(db, tenant, content_id, payload, lock=False)
    if db.get(VideoTargetRecoveryOrm, approval.id) is not None:
        raise _conflict("Read back the existing recovery receipt")
    return _new_plan(db, tenant, post, draft, approval, payload, lock=False).preview


def _receipt(db: Session, row):
    private = {"evidence_reference", "evidence_sha256", "old_target_id", "source_snapshot_hash"}
    body = {key: value for key, value in row.receipt.items() if key not in private}
    target = db.get(PublicationTargetOrm, body["target_id"], populate_existing=True)
    return {**body, "target_status": target.status if target else "missing"}


def read_recovery(db: Session, tenant, content_id, actor, key):
    post, _ = _post(db, tenant, content_id)
    approval = approval_for_content(db, post.id)
    existing = db.get(VideoTargetRecoveryOrm, approval.id) if approval and approval.tenant_id == tenant else None
    if existing is None or existing.actor_user_id != actor or existing.key_hash != fingerprint(key):
        raise video_error("VIDEO_RECOVERY_NOT_FOUND", "This recovery receipt is unavailable")
    return _receipt(db, existing)


def restore_target(db: Session, tenant, content_id, payload: RecoverTarget, key):
    post, draft, approval = _load_approval(db, tenant, content_id, payload, lock=True)
    existing = db.get(VideoTargetRecoveryOrm, approval.id, populate_existing=True)
    key_hash = fingerprint(key)
    request_hash = fingerprint(payload.model_dump(mode="json"))
    if existing is not None:
        if (existing.actor_user_id != payload.actor_user_id or existing.key_hash != key_hash
                or existing.request_hash != request_hash):
            raise _conflict("A different recovery for this approval is already recorded")
        return _receipt(db, existing)

    recovered = _new_plan(db, tenant, post, draft, approval, payload, lock=True)
    if payload.expected_recovery_digest != recovered.preview["recovery_digest"]:
        raise _conflict("The reviewed recovery changed; refresh its preview")
    target = PublicationTargetOrm(
        id=str(uuid4()), tenant_id=tenant, publication_plan_id=recovered.plan.id, channel_id=recovered.channel.id,
        platform="youtube", status="pending", scheduled_at=payload.evidence.publish_at,
    )
    witness = payload.evidence
    receipt = {**recovered.preview, "state": "restored", "target_id": target.id,
               "old_target_id": str(witness.historical_target_id), "evidence_reference": witness.reference,
               "evidence_sha256": witness.sha256}
    recovered.approval.snapshot = {**recovered.approval.snapshot, "destinations": {recovered.channel.id: recovered.destination}}
    row = VideoTargetRecoveryOrm(approval_id=approval.id, actor_user_id=payload.actor_user_id,
        key_hash=key_hash, request_hash=request_hash, receipt=receipt)
    db.add_all([target, row])
    db.flush()
    return _receipt(db, row)
