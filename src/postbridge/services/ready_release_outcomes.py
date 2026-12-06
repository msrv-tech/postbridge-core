"""Durable outcome of the original slot, independent of production and notification retries."""
from datetime import datetime, timedelta
import json
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select

from postbridge.integrations.gitsell.image_generation import PENDING, UNKNOWN
from postbridge.models.domain import (
    BridgeOrm, ChannelOrm, ContentItemOrm, MediaGenerationJobOrm, PublicationTargetOrm,
    VideoAgentExecutionOrm, VideoBatchItemOrm, VideoBatchOrm, VideoProductionJobOrm,
    VideoPublicationApprovalOrm, VideoRevisionOrm,
)
from postbridge.models.ready_release import ReadyReleaseOrm, ReadyReleaseOutcomeOrm
from postbridge.services.postbridge_workspace_content import _load_extra
from postbridge.services.video_delivery_time import DELIVERY_GRACE, utc

FINAL_NOTICE_STATES = {"missed", "verification_required"}
_UNCERTAIN_TARGET = {"processing", "publishing", "unknown"}
_CHECK_DELAY = timedelta(minutes=1)


def outcome_key(tenant_id, task_id, slot_at):
    return str(uuid5(NAMESPACE_URL, f"postbridge-ready-outcome:{tenant_id}:{task_id}:{utc(slot_at).isoformat()}"))


def _channels(session, task):
    config = json.loads(task.task_config_json or "{}")
    if task.mode == "video_autopilot":
        bridges = (config.get("auto_publication") or {}).get("bridge_ids", [])
    else:
        bridges = [(config.get("editorial_media") or {}).get("bridge_id")]
    channels = session.scalars(select(ChannelOrm).join(BridgeOrm, BridgeOrm.target_channel_id == ChannelOrm.id)
        .where(BridgeOrm.tenant_id == task.tenant_id, BridgeOrm.source_channel_id == task.channel_id,
               BridgeOrm.id.in_(bridges), ChannelOrm.tenant_id == task.tenant_id)
        .distinct().order_by(ChannelOrm.id).limit(10)).all()
    if not channels:
        # Keep a meaningful channel in the notice even when the reviewed bridge was removed.
        source = session.get(ChannelOrm, task.channel_id)
        if source and source.tenant_id == task.tenant_id:
            channels = [source]
    return [{"id": channel.id, "title": channel.title[:255], "platform": channel.platform} for channel in channels]


def record_slot(session, task, slot, result, *, now):
    """Called under the schedule row lock, in the same commit that advances its occurrence."""
    key = outcome_key(task.tenant_id, task.id, slot.slot_at)
    if session.get(ReadyReleaseOutcomeOrm, key) is not None:
        return
    release_id = result.get("release_id")
    shortage = result.get("last_shortage") or {}
    code = shortage.get("code") or result.get("code") or "READY_BUFFER_NO_READY_ISSUE"
    stage = shortage.get("stage", "approval" if result.get("code") else "materials")
    if release_id:
        stage, code = "approval", "READY_BUFFER_ADMISSION_PENDING"
    notify = task.mode != "video_autopilot" or json.loads(task.task_config_json or "{}").get("notify", True)
    session.add(ReadyReleaseOutcomeOrm(
        id=key, tenant_id=task.tenant_id, task_id=task.id, release_id=release_id,
        slot_at=slot.slot_at, deadline_at=slot.deadline_at, state="waiting", next_check_at=now,
        evidence={"actor_user_id": task.created_by, "kind": task.mode, "channels": _channels(session, task), "notify": notify,
                  "stage": stage, "reason": code, "action": "waiting_for_slot"},
    ))
    session.flush()


def bind_editorial_plan(session, task, slot_at, release_id, plan_id):
    row = session.get(ReadyReleaseOutcomeOrm, outcome_key(task.tenant_id, task.id, slot_at))
    if row and row.release_id == release_id and row.state == "waiting":
        row.evidence = {**row.evidence, "editorial_plan_id": plan_id}


def latest_outcome(session, task):
    row = session.scalar(select(ReadyReleaseOutcomeOrm).where(
        ReadyReleaseOutcomeOrm.tenant_id == task.tenant_id, ReadyReleaseOutcomeOrm.task_id == task.id
    ).order_by(ReadyReleaseOutcomeOrm.slot_at.desc()).limit(1))
    if row:
        return {"outcome_id": row.id, "slot_at": utc(row.slot_at).isoformat(),
                "deadline_at": utc(row.deadline_at).isoformat(), "state": row.state,
                "notice_state": row.notice_state,
                **{key: row.evidence[key] for key in ("stage", "reason", "action", "channels")}}


def preparation_recovery(session, task, items):
    """Report only evidence of recovery in the existing worker receipts."""
    for item in items:
        if item.status != "preparing" or not item.issue:
            continue
        receipt = item.issue["production_receipt"]
        if receipt["kind"] == "editorial":
            job = session.get(MediaGenerationJobOrm, receipt.get("media_job_id")) if receipt.get("media_job_id") else None
            if (job and job.tenant_id == task.tenant_id and job.status == "running"
                    and job.error_code in {PENDING, UNKNOWN}):
                return {"release_id": item.id, "state": "recovering", "stage": "production",
                        "reason": job.error_code, "action": "verify_existing_request"}
            continue
        execution = session.get(VideoAgentExecutionOrm, receipt["run_id"])
        if not execution or execution.tenant_id != task.tenant_id or execution.task_id != task.id:
            continue
        revisions = select(VideoRevisionOrm.id).where(VideoRevisionOrm.project_id == execution.project_id)
        if execution.batch_id:
            batches = select(VideoBatchOrm.id).where(VideoBatchOrm.tenant_id == task.tenant_id,
                (VideoBatchOrm.id == execution.batch_id)
                | (VideoBatchOrm.policy_json["root_batch_id"].as_string() == execution.batch_id))
            revisions = select(VideoBatchItemOrm.revision_id).where(VideoBatchItemOrm.batch_id.in_(batches))
        jobs = session.scalars(select(VideoProductionJobOrm).where(
            VideoProductionJobOrm.tenant_id == task.tenant_id, VideoProductionJobOrm.revision_id.in_(revisions),
            VideoProductionJobOrm.status.in_(("queued", "running"))))
        for job in jobs:
            progress = job.progress_json or {}
            if not progress.get("stage_recovery"):
                continue
            if job.stage == "assembly_recovery":
                return {"release_id": item.id, "state": "recovering", "stage": "production",
                        "reason": "VIDEO_RENDER_FAILED", "action": "retry_saved_assembly"}
            for step in (progress.get("steps") or {}).values():
                if step.get("state") in {"started", "unknown"} and step.get("kind") == "gitsell_image":
                    action = "retry_verified_frame" if step.get("first_attempt") else "verify_existing_request"
                    return {"release_id": item.id, "state": "recovering", "stage": "production",
                            "reason": "VIDEO_IMAGE_READBACK_PENDING", "action": action}


def record_admission_failure(session, release_id, code):
    from postbridge.services.ready_release_checks import shortage_stage

    row = session.scalar(select(ReadyReleaseOutcomeOrm).where(
        ReadyReleaseOutcomeOrm.release_id == release_id).with_for_update())
    if row is not None and row.state == "waiting":
        row.evidence = {**row.evidence, "reason": code, "stage": shortage_stage(code)}


def _editorial_plan(session, row, issue):
    if plan_id := row.evidence.get("editorial_plan_id"):
        return {plan_id: {issue["snapshot"]["target_channel_id"]}}, None
    content = session.get(ContentItemOrm, issue["snapshot"]["content_item_id"])
    if not content or content.tenant_id != row.tenant_id:
        return {}, None
    extra = _load_extra(content.body_structured_json)
    reference = extra.get("editorial_media") or {}
    if (reference.get("ready_release_id") == row.release_id and reference.get("task_id") == row.task_id
            and reference.get("scheduled_for") == utc(row.slot_at).isoformat() and reference.get("plan_id")):
        return {reference["plan_id"]: {issue["snapshot"]["target_channel_id"]}}, None
    return {}, extra.get("editorial_media_diagnostic")


def _plans(session, row, release):
    if row.evidence["kind"] != "video_autopilot":
        return _editorial_plan(session, row, release.issue)
    ids = [approval["approval_id"] for approval in release.issue.get("delivery_approvals", [])]
    if not ids:
        return {}, None
    approvals = session.scalars(select(VideoPublicationApprovalOrm).where(
        VideoPublicationApprovalOrm.id.in_(ids), VideoPublicationApprovalOrm.tenant_id == row.tenant_id)).all()
    if len(approvals) != len(ids):
        return {}, "READY_BUFFER_APPROVAL_UNAVAILABLE"
    if any(approval.schedule_version != 1 for approval in approvals):
        return {}, "READY_BUFFER_DELIVERY_RESCHEDULED"
    return {approval.publication_plan_id: set(approval.snapshot["destinations"]) for approval in approvals}, None


def _finish(row, state, *, stage, reason, action, now, hosted):
    row.state = state
    row.evidence = {**row.evidence, "stage": stage, "reason": reason, "action": action}
    if hosted and row.evidence.get("notify", True) and state in FINAL_NOTICE_STATES:
        row.notice_state, row.next_check_at = "pending", now
    else:
        row.next_check_at = None


def observe(session, row, *, now, hosted):
    """Read existing receipts. Only the original dispatch paths may publish or retry."""
    from postbridge.services.ready_release_checks import shortage_stage

    if row.state in FINAL_NOTICE_STATES or row.state == "delivered":
        return
    row.next_check_at = now + _CHECK_DELAY
    by = utc(row.deadline_at)
    release = session.get(ReadyReleaseOrm, row.release_id) if row.release_id else None
    visible = release and release.task_id == row.task_id and release.issue
    plans, diagnostic = _plans(session, row, release) if visible else ({}, None)
    if plans and row.evidence["kind"] == "video_autopilot":
        by = utc(row.slot_at) + DELIVERY_GRACE
        row.deadline_at = by
    if not plans:
        if now < by:
            row.next_check_at = by
            return
        cause = diagnostic or row.evidence["reason"]
        if cause == "READY_BUFFER_ADMISSION_PENDING":
            cause = "READY_BUFFER_ADMISSION_DEADLINE_MISSED"
        if cause == "READY_BUFFER_APPROVAL_UNAVAILABLE":
            _finish(row, "verification_required", stage="delivery", reason=cause,
                    action="verify_existing_delivery", now=now, hosted=hosted)
        else:
            action = "kept_draft" if visible and diagnostic != "READY_BUFFER_DELIVERY_RESCHEDULED" else "stopped_for_slot"
            _finish(row, "missed", stage=shortage_stage(cause) if diagnostic else row.evidence["stage"],
                    reason=cause, action=action, now=now, hosted=hosted)
        return
    targets = session.scalars(select(PublicationTargetOrm).where(
        PublicationTargetOrm.tenant_id == row.tenant_id, PublicationTargetOrm.publication_plan_id.in_(plans)
    ).order_by(PublicationTargetOrm.id)).all()
    # A missing destination row cannot prove delivery. Accepted provider IDs
    # are tracked by the ordinary target path, never by creating a new target.
    expected = {(plan, channel) for plan, channels in plans.items() for channel in channels}
    actual = {(target.publication_plan_id, target.channel_id) for target in targets}
    complete_plans = bool(expected) and len(targets) == len(expected) and actual == expected
    if complete_plans and all(t.status == "published" and t.external_post_id and t.published_at
                              and utc(t.published_at) < by for t in targets):
        _finish(row, "delivered", stage="delivery", reason="READY_BUFFER_DELIVERED",
                action="published_in_slot", now=now, hosted=hosted)
        return
    if now < by:
        row.next_check_at = min(row.next_check_at, by)
        recovering = next((t for t in targets if t.status in _UNCERTAIN_TARGET or t.retry_count > 0
                           and t.status == "pending"), None)
        if recovering:
            check = recovering.status in _UNCERTAIN_TARGET
            row.state = "recovering"
            row.evidence = {**row.evidence, "stage": "delivery",
                "reason": recovering.error_code or "READY_BUFFER_DELIVERY_UNCONFIRMED",
                "action": "verify_existing_delivery" if check else "retry_original_target"}
        else:
            row.state = "waiting"
            row.evidence = {**row.evidence, "stage": "delivery",
                            "reason": "READY_BUFFER_DELIVERY_PENDING", "action": "waiting_for_slot"}
        return
    ambiguous = (not complete_plans
                 or any(t.status in _UNCERTAIN_TARGET or t.status == "published"
                        and (not t.published_at or not t.external_post_id or utc(t.published_at) >= by) for t in targets))
    failed = next((t for t in targets if t.status != "published" and t.error_code), None)
    reason = "READY_BUFFER_DELIVERY_UNCONFIRMED" if ambiguous else (
        failed.error_code if failed else "READY_BUFFER_DEADLINE_MISSED")
    affected = {target.channel_id for target in targets if target.status != "published" or not target.published_at
                or not target.external_post_id or utc(target.published_at) >= by}
    if not complete_plans:
        affected.update(channel for _, channel in expected - actual)
    if channels := [channel for channel in row.evidence["channels"] if channel["id"] in affected]:
        row.evidence = {**row.evidence, "channels": channels}
    _finish(row, "verification_required" if ambiguous else "missed", stage="delivery", reason=reason,
            action="verify_existing_delivery" if ambiguous else "stopped_for_slot", now=now, hosted=hosted)


def notice_payload(row):
    return {"tenant_id": row.tenant_id, "task_id": row.task_id, "slot_at": utc(row.slot_at).isoformat(),
            "state": row.state, **{key: row.evidence[key] for key in
            ("actor_user_id", "stage", "reason", "action", "channels")}}
