"""Read the trusted schedule origin of a managed revision or post."""

from uuid import UUID

from sqlalchemy import or_, select

from postbridge.models.domain import (
    AgentRunOrm, VideoAgentExecutionOrm, VideoBatchItemOrm, VideoBatchOrm, VideoProjectOrm, VideoRevisionOrm,
)
from postbridge.models.ready_release import ReadyReleaseBufferOrm, ReadyReleaseOrm
from postbridge.services.video_media import video_error


def schedule_execution(db, tenant_id, revision_id):
    """Derive ancestry from persisted project and batch links, never post metadata."""
    revision = db.get(VideoRevisionOrm, revision_id)
    project = db.get(VideoProjectOrm, revision.project_id) if revision else None
    if not project or project.tenant_id != tenant_id:
        raise video_error("VIDEO_POST_NOT_FOUND", "Video post not found")
    executions = list(db.scalars(select(VideoAgentExecutionOrm).where(
        VideoAgentExecutionOrm.project_id == project.id)))
    batches = db.scalars(select(VideoBatchOrm).join(VideoBatchItemOrm, VideoBatchItemOrm.batch_id == VideoBatchOrm.id)
        .where(or_(VideoBatchItemOrm.project_id == project.id, VideoBatchItemOrm.revision_id == revision.id)))
    for batch in batches:
        policy = batch.policy_json or {}
        root = db.get(VideoBatchOrm, policy["root_batch_id"]) if policy.get("root_batch_id") else batch
        if not root or root.tenant_id != tenant_id or batch.tenant_id != tenant_id:
            raise video_error("VIDEO_APPROVAL_CONFLICT", "The video origin could not be verified")
        root_policy = root.policy_json or {}
        if root_policy.get("root_batch_id"):
            raise video_error("VIDEO_APPROVAL_CONFLICT", "The video batch origin could not be verified")
        run_id = root_policy.get("agent_run_id")
        child_hint = policy.get("agent_run_id")
        attached = list(db.scalars(select(VideoAgentExecutionOrm).where(VideoAgentExecutionOrm.batch_id == root.id)))
        if attached:
            if any(hint and any(value.id != hint for value in attached) for hint in (run_id, child_hint)):
                raise video_error("VIDEO_APPROVAL_CONFLICT", "The video batch origin could not be verified")
            executions.extend(attached)
        elif run_id or child_hint:
            # A legacy voice batch can extend an already linked single project.
            # Its hint alone cannot establish the link.
            if not any(value.id == run_id == child_hint and value.project_id == project.id for value in executions):
                raise video_error("VIDEO_APPROVAL_CONFLICT", "The video batch origin could not be verified")
    by_id = {execution.id: execution for execution in executions}
    if not by_id:
        # Schedule-created single projects also carry their stable request key.
        # Treat its presence without an execution as damaged ancestry.
        if project.request_key.startswith("agent-video:") or revision.request_key.startswith("agent-video:"):
            raise video_error("VIDEO_APPROVAL_CONFLICT", "The video origin could not be verified")
        return None
    if len(by_id) != 1:
        raise video_error("VIDEO_APPROVAL_CONFLICT", "The video has conflicting schedule origins")
    execution = next(iter(by_id.values()))
    run = db.get(AgentRunOrm, execution.id)
    if (execution.tenant_id != tenant_id or not run or run.tenant_id != tenant_id
            or run.agent_task_id != execution.task_id):
        raise video_error("VIDEO_APPROVAL_CONFLICT", "The video origin could not be verified")
    return execution


def release_origin(db, execution):
    if not execution:
        return None
    snapshot = execution.input_snapshot
    marker = snapshot.get("ready_buffer_release_id")
    if marker:
        try:
            if str(UUID(marker)) != marker:
                raise ValueError
        except (ValueError, TypeError, AttributeError) as exc:
            raise video_error("VIDEO_APPROVAL_CONFLICT", "The prepared video origin could not be verified") from exc
        return marker
    if not snapshot.get("ready_buffer_preparation"):
        return None
    # Older buffered producers obtained the marker when the legacy release was staged.
    releases = list(db.scalars(select(ReadyReleaseOrm.id).join(
        ReadyReleaseBufferOrm, ReadyReleaseBufferOrm.task_id == ReadyReleaseOrm.task_id).where(
        ReadyReleaseBufferOrm.tenant_id == execution.tenant_id, ReadyReleaseOrm.task_id == execution.task_id,
        ReadyReleaseOrm.issue["production_receipt"]["run_id"].as_string() == execution.id).limit(2)))
    if len(releases) != 1:
        raise video_error("VIDEO_APPROVAL_CONFLICT", "The prepared video origin could not be verified")
    return releases[0]


def require_approval_origin(db, tenant_id, receipt, *, run_id, release_id):
    execution = schedule_execution(db, tenant_id, receipt.revision_id)
    marker = release_origin(db, execution)
    if not marker and not release_id:
        return
    release = db.get(ReadyReleaseOrm, marker, populate_existing=True) if marker else None
    binding = ((release.issue or {}).get("binding") or {}).get("deliverable") if release else None
    if (not release or marker != release_id or execution.id != run_id or release.task_id != execution.task_id
            or release.status != "claimed" or not binding or binding.get("run_id") != execution.id
            or not any(output["content_item_id"] == receipt.content_item_id and output["revision_id"] == receipt.revision_id
                       for output in binding.get("outputs", ()))):
        raise video_error("VIDEO_APPROVAL_CONFLICT", "Use the all-language approval for the assigned ready release")
