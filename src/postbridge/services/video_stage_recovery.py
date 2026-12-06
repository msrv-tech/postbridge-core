"""Recovery of one admitted scheduled video job using its existing reservation."""

from datetime import timedelta

from sqlalchemy import select

from postbridge.domain.errors import PostbridgeError
from postbridge.models.domain import (
    AgentRunOrm, AgentTaskOrm, VideoAgentExecutionOrm, VideoBatchItemOrm, VideoBatchOrm, VideoPostDraftOrm,
    VideoProductionJobOrm,
)

RECOVERY = "stage_recovery"


def enroll_scheduled_job(db, job, revision):
    """Only newly started scheduled jobs receive the recovery policy."""
    project_run = db.scalar(select(VideoAgentExecutionOrm.id).join(AgentRunOrm, AgentRunOrm.id == VideoAgentExecutionOrm.id)
        .where(VideoAgentExecutionOrm.tenant_id == job.tenant_id, VideoAgentExecutionOrm.project_id == revision.project_id,
               VideoAgentExecutionOrm.input_snapshot["video"]["request_key"].as_string() == revision.request_key,
               AgentRunOrm.trigger_type == "scheduled", AgentRunOrm.status.in_(("queued", "running"))))
    if not project_run:
        batch = db.scalar(select(VideoBatchOrm).join(VideoBatchItemOrm, VideoBatchItemOrm.batch_id == VideoBatchOrm.id)
            .where(VideoBatchOrm.tenant_id == job.tenant_id, VideoBatchItemOrm.revision_id == revision.id))
        project_run = batch.policy_json.get("agent_run_id") if batch else None
    execution = db.get(VideoAgentExecutionOrm, project_run) if project_run else None
    run = db.get(AgentRunOrm, project_run) if execution else None
    task = db.get(AgentTaskOrm, execution.task_id) if execution else None
    if (task and task.tenant_id == job.tenant_id and task.status == "active" and run
            and run.tenant_id == job.tenant_id and run.trigger_type == "scheduled"
            and run.status in {"queued", "running"}):
        job.progress_json = {**(job.progress_json or {}), RECOVERY: {"run_id": run.id}}


def current_paid_recovery(engine):
    with engine.factory() as db:
        job = db.get(VideoProductionJobOrm, engine.job_id)
        run_id = engine.progress[RECOVERY]["run_id"]
        execution = db.get(VideoAgentExecutionOrm, run_id)
        run = db.get(AgentRunOrm, run_id)
        task = db.get(AgentTaskOrm, execution.task_id) if execution else None
        if (not job or job.status != "running" or job.lease_token != engine.token or not task
                or task.tenant_id != job.tenant_id or task.status != "active"
                or task.created_by != execution.input_snapshot.get("created_by")
                or not run or run.status not in {"queued", "running"}):
            return False
        if release_id := execution.input_snapshot.get("ready_buffer_release_id"):
            from postbridge.services.ready_release_refill import preparation_is_current
            return preparation_is_current(db, release_id, job.tenant_id)
        return True


def remember_assembly(db, job_id, token, scenes):
    job = db.scalar(select(VideoProductionJobOrm).where(VideoProductionJobOrm.id == job_id).with_for_update())
    if job.status != "running" or job.lease_token != token:
        raise InterruptedError("Video assembly lost its worker lease")
    progress = job.progress_json or {}
    if RECOVERY in progress and not progress[RECOVERY].get("assembly"):
        job.progress_json = {**progress, RECOVERY: {**progress[RECOVERY],
            "assembly": {"revision_id": job.revision_id, "scenes": scenes}}}
    db.commit()


def recover_assembly(job, code, now):
    progress = job.progress_json or {}
    recovery = progress.get(RECOVERY) or {}
    if (code not in {"VIDEO_RENDER_FAILED", "VIDEO_INVALID_OUTPUT"} or not recovery.get("assembly")
            or recovery.get("assembly_retry") or job.attempts >= 3):
        return False
    job.progress_json = {**progress, RECOVERY: {**recovery,
        "assembly_retry": {"failed_with": code, "at": now.isoformat()}}}
    job.status, job.stage, job.error_code = "queued", "assembly_recovery", None
    job.lease_until = now + timedelta(seconds=20)
    return True


def has_scheduled_recovery(db, approval):
    if not approval.auto_agent_run_id:
        return False
    draft = db.get(VideoPostDraftOrm, approval.post_draft_id)
    if not draft:
        return False
    job = db.scalar(select(VideoProductionJobOrm).where(VideoProductionJobOrm.revision_id == draft.revision_id))
    recovery = (job.progress_json or {}).get(RECOVERY, {}) if job else {}
    return recovery.get("run_id") == approval.auto_agent_run_id


def provider_rejected_before_publication(db, target, snapshot):
    from postbridge.services.video_delivery_state import VideoDeliveryContext

    if (target.platform not in {"youtube", "instagram", "tiktok"}
            or target.error_code != f"EXTERNAL_API_{target.platform.upper()}_REJECTED" or target.external_post_id):
        return False
    try:
        state = VideoDeliveryContext(db, target.id, snapshot).state
    except (PostbridgeError, ValueError):
        return False
    return isinstance(state, dict) and state.get("phase") == "rejected" and not any(
        state.get(field) for field in ("external_id", "upload_url", "publish_id", "container_id"))


def target_recovery_state(db, target, approval, *, window_open):
    return {
        "delivery_retry_safe": (window_open and target.status == "failed" and target.retry_count == 0
                                and provider_rejected_before_publication(db, target, approval.snapshot)),
        "reconciliation_required": target.status == "unknown",
    }
