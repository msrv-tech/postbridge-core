"""Owner-started, slotless video preparation in the existing ready buffer."""

from datetime import UTC, datetime, timedelta
import json
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, uuid5

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import select

from postbridge.agent.tools import fingerprint_text
from postbridge.config import get_settings
from postbridge.domain.errors import PostbridgeError, ValidationError
from postbridge.models.domain import (
    AgentRunOrm, ContentItemOrm, PublicationPlanOrm, VideoAgentExecutionOrm, VideoProductionJobOrm, VideoRevisionOrm,
)
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.services import ready_release_buffer as buffer
from postbridge.services.material_selections import _assert_actor, material_error
from postbridge.services.ready_release_checks import _video_snapshot, assert_production_route, shortage_stage
from postbridge.services.topic_novelty import INDEX_PENDING, Topic, TopicHistory, lock_channel
from postbridge.services.video_frame_sources import completed_frame_sources
from postbridge.services.video_publication import fingerprint, publication_view
from postbridge.services.video_studio import job_usage

MODE = "prepared_video"


class ReviewVersion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor_user_id: str = Field(min_length=1, max_length=128)
    expected_review_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


class ApproveReview(ReviewVersion):
    decision: Literal["approved"]
    facts: Literal["verified", "no_factual_claims"]
    rights_and_attribution_confirmed: StrictBool


class RejectReview(ReviewVersion):
    decision: Literal["rejected"]


StockReview = Annotated[ApproveReview | RejectReview, Field(discriminator="decision")]


def is_prepared(row):
    return bool(row and row.settings.get("source_mode") == MODE)


def _assert_owner(task, actor):
    if task.created_by != actor or not actor:
        raise buffer._error("CONSENT_REQUIRED", "The current schedule owner is required")
    settings = get_settings()
    if settings.postbridge_app_mode != "saas" or not settings.saas_base_url or not settings.status_event_webhook_token:
        raise buffer._error("CONSENT_REQUIRED", "Hosted workspace authorization is required")
    try:
        _assert_actor(task)
    except httpx.HTTPError:
        raise material_error("MATERIAL_AUTH_SERVICE_UNAVAILABLE", "Workspace access could not be verified") from None


def prepare_authorized(task, actor, key):
    _assert_owner(task, actor)
    if not key or not 8 <= len(key) <= 64:
        raise buffer._error("SETTINGS_REQUIRED", "Supply the original preparation request key")


def validate_schedule(db, task):
    from postbridge.services.video_schedules import validate_template

    if task.mode != "video_autopilot" or task.status != "active" or not task.schedule_cron or not task.next_run_at:
        raise buffer._error("CONSENT_REQUIRED", "Choose an active timed video schedule")
    config = validate_template(json.loads(task.task_config_json), task.goal_text)
    if (config.video.mode != "autopilot" or not config.production_lead_minutes or not config.auto_publication
            or config.material_source_task_id or config.material_folder
            or any(scene.asset_id for scene in config.video.scenes)):
        raise buffer._error("CONSENT_REQUIRED", "Review timed delivery for a generated-only video schedule")
    settings = get_settings()
    if settings.postbridge_app_mode != "saas" or not settings.saas_base_url or not settings.status_event_webhook_token:
        raise buffer._error("CONSENT_REQUIRED", "Hosted workspace authorization is required")
    try:
        assert_production_route(db, task)
    except httpx.HTTPError:
        raise material_error("MATERIAL_AUTH_SERVICE_UNAVAILABLE", "Workspace access could not be verified") from None


def reserve_stock(db, task, run_id):
    row = buffer._buffer(db, task)
    if not is_prepared(row):
        raise buffer._error("SETTINGS_REQUIRED", "Enable the prepared video buffer before starting a release")
    validate_schedule(db, task)
    policy_hash = buffer._policy(task, row)
    if len(buffer._eligible(db, row, policy_hash)) >= row.settings["horizon"]:
        raise buffer._error("FULL", "The ready buffer reached the configured horizon")
    release_id = str(uuid5(NAMESPACE_URL, f"postbridge:prepared-video:{task.tenant_id}:{task.id}:{run_id}"))
    db.add(ReadyReleaseOrm(id=release_id, task_id=task.id, policy_hash=policy_hash, status="preparing",
        material_fingerprint=fingerprint([MODE, task.id, run_id]), material={"source_mode": MODE, "run_id": run_id},
        issue={"production_receipt": {"kind": "video", "run_id": run_id}}))
    return {"ready_buffer_preparation": True, "ready_buffer_release_id": release_id,
            "ready_buffer_source_mode": MODE, "ready_buffer_policy_epoch": row.policy_epoch,
            "ready_buffer_policy_hash": policy_hash}


def _current(db, task, item, execution):
    row = buffer._buffer(db, task)
    marker = execution.input_snapshot
    if (not is_prepared(row) or task.status != "active" or execution.tenant_id != task.tenant_id
            or execution.task_id != task.id or item.task_id != task.id or item.material.get("run_id") != execution.id
            or marker.get("ready_buffer_source_mode") != MODE or marker.get("ready_buffer_release_id") != item.id
            or not marker.get("ready_buffer_preparation") or marker.get("publish_at") is not None
            or item.material.get("source_mode") != MODE or marker.get("created_by") != task.created_by
            or marker.get("ready_buffer_policy_epoch") != row.policy_epoch
            or marker.get("ready_buffer_policy_hash") != item.policy_hash or item.policy_hash != buffer._policy(task, row)):
        raise buffer._error("POLICY_CHANGED", "Approval for this preparation is no longer current")
    return row


def require_current_preparation(db, task, item, *, execution_id=None):
    execution = db.get(VideoAgentExecutionOrm, item.material.get("run_id"), populate_existing=True)
    run = db.get(AgentRunOrm, execution.id, populate_existing=True) if execution else None
    if (not run or run.status not in {"queued", "running"} or run.tenant_id != task.tenant_id
            or run.agent_task_id != task.id or item.status != "preparing"
            or execution_id and execution.id != execution_id):
        raise buffer._error("POLICY_CHANGED", "This video production no longer has current approval")
    _current(db, task, item, execution)
    validate_schedule(db, task)


def _lookup(db, tenant, task_id, run_id, *, lock):
    task = buffer._task(db, tenant, task_id, lock=lock)
    execution = db.get(VideoAgentExecutionOrm, run_id, populate_existing=True)
    run = db.get(AgentRunOrm, run_id, populate_existing=True) if execution else None
    if (not run or run.tenant_id != tenant or run.agent_task_id != task_id or execution.tenant_id != tenant
            or execution.task_id != task_id or execution.input_snapshot.get("ready_buffer_source_mode") != MODE):
        raise buffer._error("NOT_FOUND", "Video preparation not found")
    item = db.get(ReadyReleaseOrm, execution.input_snapshot.get("ready_buffer_release_id"), populate_existing=True)
    if (not item or item.task_id != task_id or item.material != {"source_mode": MODE, "run_id": run_id}):
        raise buffer._error("NOT_FOUND", "Video preparation not found")
    return task, execution, run, item


def _snapshot(db, task, item, execution):
    row = _current(db, task, item, execution)
    snapshot = _video_snapshot(db, task, item.issue["production_receipt"], item.material, prepared=True)
    outputs = sorted(snapshot["outputs"], key=lambda output: output["content_item_id"])
    expected = execution.input_snapshot["count"] * (1 + len(execution.input_snapshot["variants"]))
    if len(outputs) != expected or len({output["content_item_id"] for output in outputs}) != expected:
        raise buffer._error("PRODUCTION_PENDING", "Wait for the complete original video batch")
    content_ids = [output["content_item_id"] for output in outputs]
    if db.scalar(select(PublicationPlanOrm.id).where(
            PublicationPlanOrm.tenant_id == task.tenant_id, PublicationPlanOrm.content_item_id.in_(content_ids)).limit(1)):
        raise buffer._error("ISSUE_CHANGED", "A prepared output already has a publication plan")
    reviews = []
    for output in outputs:
        revision = db.get(VideoRevisionOrm, output["revision_id"])
        job = db.scalar(select(VideoProductionJobOrm).where(
            VideoProductionJobOrm.tenant_id == task.tenant_id, VideoProductionJobOrm.revision_id == revision.id))
        if not job or job_usage(job)["uncertain"]:
            raise buffer._error("PRODUCTION_PENDING", "Wait for the original generation result to be reconciled")
        view = publication_view(db, task.tenant_id, output["content_item_id"])
        reviews.append({"content_item_id": output["content_item_id"], "project_id": revision.project_id,
            "revision_id": revision.id, "version": revision.version, "language": output["language"],
            "final_asset_id": view["snapshot"]["output_asset_id"], "snapshot_hash": view["snapshot_hash"],
            "text": view["snapshot"]["text"], "bridge_ids": output["approval"]["bridge_ids"],
            "frame_sources": completed_frame_sources(revision, job.progress_json or {})})
    review_hash = fingerprint([task.tenant_id, task.id, task.channel_id, execution.id, item.id, task.created_by,
                               row.policy_epoch, item.policy_hash, reviews])
    return {**snapshot, "outputs": outputs}, reviews, review_hash


def _novelty(db, task, outputs):
    history = TopicHistory(db, task.tenant_id, task.channel_id,
                           exclude_content_ids={item["content_item_id"] for item in outputs})
    episodes = {}
    for output in outputs:
        # Revision ordering is stable even when an output has several language variants.
        prior = episodes.get(output["project_id"])
        if prior is None or output["version"] < prior["version"]:
            episodes[output["project_id"]] = output
    for output in episodes.values():
        content = db.get(ContentItemOrm, output["content_item_id"], populate_existing=True)
        urls = tuple(frame["record_url"] for frame in output["frame_sources"])
        topic = Topic(content.title or "", content.body_markdown or "", urls=urls)
        decision = history.compare(topic)
        if decision["decision"] == "repeat":
            raise buffer._error("TOPIC_REPEAT", "This topic repeats the channel history")
        if decision["decision"] != "fresh":
            raise ValidationError(code=INDEX_PENDING, message="Wait for the existing topic index")
        history.entries.append(("content_item", content.id, topic))
        history.embedding_fingerprints[("content_item", content.id)] = fingerprint_text(topic.embedding_text)


def _response(run_id, item, **fields):
    status = "rejected" if (item.issue or {}).get("editorial_review", {}).get("decision") == "rejected" else item.status
    result = {"run_id": run_id, "release_id": item.id, "status": status, **fields}
    if review := fields.get("review"):
        if "review_hash" not in fields:
            result.update(review_hash=review["review_hash"], decision=review["decision"])
    return result


def _decision_response(run_id, item, proof):
    status = "ready" if proof["decision"] == "approved" else "rejected"
    return _response(run_id, item, status=status, review=proof)


def read_review(db, tenant, task_id, run_id):
    task, execution, run, item = _lookup(db, tenant, task_id, run_id, lock=False)
    decision = (item.issue or {}).get("editorial_review")
    if item.status in {"claimed", "invalidated"}:
        return _response(run_id, item, review=decision)
    if run.status != "awaiting_review":
        return _response(run_id, item, reason=run.error_code or "VIDEO_NOT_READY")
    try:
        _, outputs, checksum = _snapshot(db, task, item, execution)
    except PostbridgeError as exc:
        return _response(run_id, item, reason=exc.code)
    reason = {}
    if item.status == "preparing":
        try:
            _novelty(db, task, outputs)
        except PostbridgeError as exc:
            reason["reason"] = exc.code
    return _response(run_id, item, review_hash=checksum, outputs=outputs, review=decision, **reason)


def resolve_review(db, tenant, task_id, run_id, body):
    task, execution, _, item = _lookup(db, tenant, task_id, run_id, lock=True)
    _assert_owner(task, body.actor_user_id)
    prior = (item.issue or {}).get("editorial_review")
    decision = body.model_dump(exclude={"expected_review_hash"}, exclude_none=True)
    if prior:
        if prior["review_hash"] == body.expected_review_hash and prior["decision_payload"] == decision:
            return _decision_response(run_id, item, prior)
        raise buffer._error("ISSUE_CHANGED", "This video already has an editorial decision")
    if item.status != "preparing":
        raise buffer._error("ISSUE_CHANGED", "This preparation is no longer open")
    validate_schedule(db, task)
    lock_channel(db, tenant, task.channel_id)
    snapshot, outputs, checksum = _snapshot(db, task, item, execution)
    if checksum != body.expected_review_hash:
        raise buffer._error("ISSUE_CHANGED", "Reload the current video before reviewing it")
    if body.decision == "approved":
        if not body.rights_and_attribution_confirmed:
            raise buffer._error("CONSENT_REQUIRED", "Confirm rights and attribution for every output")
        _novelty(db, task, outputs)
    prior = {"review_hash": checksum, "decision": body.decision, "decision_payload": decision,
             "checked_at": datetime.now(UTC).isoformat(),
             "evidence_hash": fingerprint(outputs)}
    item.issue = {**item.issue, "editorial_review": prior}
    if body.decision == "approved":
        item.issue = {**item.issue, "snapshot": snapshot, "hash": fingerprint(snapshot)}
        item.status = "ready"
    else:
        item.status = "invalidated"
    db.flush()
    return _decision_response(run_id, item, prior)


def approved_snapshot(db, task, item):
    interim = (item.issue or {}).get("editorial_review") or {}
    if interim.get("decision") != "approved":
        raise buffer._error("ISSUE_CHANGED", "This video needs editorial approval")
    execution = db.get(VideoAgentExecutionOrm, item.material["run_id"], populate_existing=True)
    if not execution:
        raise buffer._error("ISSUE_CHANGED", "The original prepared video is unavailable")
    validate_schedule(db, task)
    lock_channel(db, task.tenant_id, task.channel_id)
    snapshot, outputs, checksum = _snapshot(db, task, item, execution)
    if interim["review_hash"] != checksum:
        raise buffer._error("ISSUE_CHANGED", "The reviewed video changed")
    _novelty(db, task, outputs)
    return snapshot


def observe(db, task, row, now):
    """Observe manually authorized work without starting another run."""
    for item in buffer._eligible(db, row, buffer._policy(task, row)):
        run = db.get(AgentRunOrm, item.material["run_id"], populate_existing=True)
        if not run or run.status in {"failed", "cancelled"}:
            item.status = "invalidated"
            code = (run.error_code if run else None) or "READY_BUFFER_PRODUCTION_FAILED"
            buffer.record_shortage(db, task.tenant_id, task.id, code, stage=shortage_stage(code), now=now)
    row.next_refill_at = now + timedelta(minutes=1)
    db.commit()
