"""Replenish enabled schedules through the existing catalogue and producer workers."""

from datetime import UTC, datetime, timedelta
import json
from uuid import NAMESPACE_URL, uuid5

import httpx
from sqlalchemy import select

from postbridge.config import get_settings
from postbridge.domain.errors import PostbridgeError
from postbridge.models.domain import AgentRunOrm, AgentTaskOrm, MaterialSelectionOrm, MediaGenerationJobOrm
from postbridge.models.ready_release import ReadyReleaseBufferOrm, ReadyReleaseOrm
from postbridge.services import editorial_media, material_selections, ready_release_buffer as buffer
from postbridge.services.verified_materials import is_verified
from postbridge.services.ready_release_checks import assert_material_input, assert_production_route, shortage_stage
from postbridge.services.topic_novelty import INDEX_PENDING, TopicHistory, lock_channel, selection_topic
from postbridge.services.video_schedules import enqueue_video_agent_run, utc, validate_template

REFILL_INTERVAL = timedelta(minutes=1)
REFILL_LEASE = timedelta(minutes=4)


def configured_source(db, task, settings):
    config = json.loads(task.task_config_json or "{}")
    if task.mode == "video_autopilot":
        template = validate_template(config, task.goal_text)
        if not template.auto_publication or not template.production_lead_minutes or settings.generate_image:
            raise buffer._error("VIDEO_CONSENT_REQUIRED", "Confirm timed delivery and reviewed video bridges")
        source_id = template.material_source_task_id
        if settings.material_source_task_id and str(settings.material_source_task_id) != source_id:
            raise buffer._error("MATERIAL_SOURCE_INVALID", "Use the material task selected by the video schedule")
    elif editorial_media.STRATEGY in config:
        source_id = settings.material_source_task_id
        if settings.generate_image and get_settings().postbridge_app_mode != "saas":
            raise buffer._error("IMAGE_BUDGET_REQUIRED", "Image generation requires a hosted workspace budget")
    else:
        raise buffer._error("SCHEDULE_REQUIRED", "Choose a video or single-image editorial schedule")
    source = material_selections.source_task(db, task.tenant_id, source_id)
    if source.channel_id != task.channel_id or not source.created_by:
        raise buffer._error("MATERIAL_SOURCE_INVALID", "Select an authorized material task on this source channel")
    config = json.loads(source.task_config_json)["materials"]["source"]
    policy = material_selections.validate_buffer_probes(config, settings.sources)
    if task.mode != "video_autopilot" and policy.min_frames != 1:
        raise buffer._error("MATERIAL_SOURCE_INVALID", "An editorial cover needs a source policy that permits one image")
    return source, material_selections._policy_revision(config)


def require_current_preparation(db, release_id, tenant_id, *, execution_id=None, media_job_id=None):
    item = db.get(ReadyReleaseOrm, release_id)
    task = db.get(AgentTaskOrm, item.task_id, populate_existing=True) if item else None
    row = buffer._buffer(db, task) if task and task.tenant_id == tenant_id and task.status == "active" else None
    if not row or item.status != "preparing" or item.policy_hash != buffer._policy(task, row):
        raise buffer._error("POLICY_CHANGED", "This production no longer has current schedule approval")
    if item.material.get("source_mode") == "prepared_video":
        from postbridge.services.prepared_video_stock import require_current_preparation as require_prepared_video

        require_prepared_video(db, task, item, execution_id=execution_id)
        return
    if item.material.get("source_mode") == "prepared_editorial":
        from postbridge.services.prepared_editorial_stock import require_image_preparation

        require_image_preparation(db, task, item, media_job_id)
        return
    assert_production_route(db, task)
    if not material_snapshot(db, task, row, item.material):
        raise buffer._error("READY_BUFFER_MATERIALS_CHANGED", "The approved source evidence no longer matches")
    assert_material_input(db, task, item.material, generate_image=row.settings.get("generate_image", False))


def preparation_is_current(db, release_id, tenant_id):
    try:
        require_current_preparation(db, release_id, tenant_id)
    except (PostbridgeError, httpx.HTTPError):
        return False
    return True


def material_snapshot(db, task, row, material):
    settings = buffer.ReadyBufferSettings.model_validate(row.settings)
    try:
        source, revision = configured_source(db, task, settings)
    except PostbridgeError:
        return None
    selection = db.get(MaterialSelectionOrm, material["evidence_id"])
    if (selection and selection.tenant_id == task.tenant_id and selection.source_task_id == source.id
            and selection.snapshot["source_revision"] == revision
            and {frame["asset_id"] for frame in selection.snapshot["frames"]} == set(material["asset_ids"])):
        snapshot = selection.snapshot
        verified = is_verified(snapshot)
        origin = snapshot.get("source_search")
        if verified and ([frame["asset_id"] for frame in snapshot["frames"]] != material["asset_ids"]
                         or snapshot.get("buffer_search", {}).get("task_id") != task.id):
            return None
        if origin or verified:
            from postbridge.services.material_stock import source_authorizes_stock

            if origin and (origin["actor_id"] != source.created_by or
                           snapshot.get("buffer_search", {}).get("task_id") != task.id):
                return None
            try:
                if not source_authorizes_stock(source, snapshot):
                    return None
            except (PostbridgeError, httpx.HTTPError):
                return None
        return snapshot
    return None


def _lock(db, task_id, tenant_id):
    return db.scalar(select(AgentTaskOrm).where(AgentTaskOrm.id == task_id, AgentTaskOrm.tenant_id == tenant_id,
        AgentTaskOrm.status == "active").with_for_update(skip_locked=True).execution_options(populate_existing=True))


def _editorial_prepare(db, task, item, settings, snapshot):
    from postbridge.services.editorial_image_billing import ORIGIN, ORIGIN_KEY, PLATFORM_IMAGE_POLICY

    draft = material_selections.create_verified_draft(db, task, snapshot, settings.editorial_language)
    receipt = {"kind": "editorial", "content_item_id": draft.id}
    if settings.generate_image:
        job_id = str(uuid5(NAMESPACE_URL, f"postbridge:ready-image:{item.id}"))
        policy = {PLATFORM_IMAGE_POLICY: 1} if get_settings().postbridge_app_mode == "saas" else {}
        db.add(MediaGenerationJobOrm(id=job_id, tenant_id=task.tenant_id, requester_user_id=task.created_by,
            content_item_id=draft.id, target="media", status="pending", correlation_id=f"ready-buffer:{item.id}",
            request_payload={**policy, ORIGIN_KEY: ORIGIN, "target": "media", "title": draft.title,
                             "content_md": draft.body_markdown, "content_item_id": draft.id,
                             "ready_buffer_release_id": item.id}))
        receipt["media_job_id"] = job_id
    return receipt


def _start_one(db, task, row, settings, items):
    if any(item.status == "preparing" for item in items):
        return
    for item in items:
        if item.status != "materials_ready":
            continue
        snapshot = material_snapshot(db, task, row, item.material)
        if not snapshot:
            item.status = "invalidated"
            buffer.record_shortage(db, task.tenant_id, task.id, "READY_BUFFER_MATERIALS_CHANGED",
                                   stage="materials", now=datetime.now(UTC))
            continue
        try:
            with db.begin_nested():
                assert_production_route(db, task)
                assert_material_input(db, task, item.material, generate_image=settings.generate_image)
                lock_channel(db, task.tenant_id, task.channel_id)
                decision = TopicHistory(db, task.tenant_id, task.channel_id, exclude_selection=snapshot["version"]).compare(
                    selection_topic(snapshot))
                if decision["decision"] != "fresh":
                    raise material_selections._TopicBlocked(decision)
                if task.mode == "video_autopilot":
                    run = enqueue_video_agent_run(db, tenant_id=task.tenant_id, task_id=task.id,
                                                  occurrence_key=item.id, buffer_material=snapshot)
                    if not run:
                        return
                    receipt = {"kind": "video", "run_id": run.id}
                else:
                    receipt = _editorial_prepare(db, task, item, settings, snapshot)
                receipt["verified_source"] = True
                if not buffer.stage_production(db, task.tenant_id, task.id, item.id, lambda *_: receipt):
                    raise buffer._error("MATERIALS_UNAVAILABLE", "The verified materials are no longer available")
                if "topic_novelty" in item.material:
                    item.material = {**item.material, "topic_novelty": decision}
        except material_selections._TopicBlocked as exc:
            item.material = {**item.material, "topic_novelty": exc.decision}
            code = INDEX_PENDING
            if exc.decision["decision"] == "repeat":
                item.status = "invalidated"
                code = "READY_BUFFER_TOPIC_REPEAT"
            buffer.record_shortage(db, task.tenant_id, task.id, code, stage="materials", now=datetime.now(UTC))
            continue
        except (PostbridgeError, httpx.HTTPError) as exc:
            code = getattr(exc, "code", "MATERIAL_AUTH_SERVICE_UNAVAILABLE")
            buffer.record_shortage(db, task.tenant_id, task.id, code, stage=shortage_stage(code), now=datetime.now(UTC))
        return


def _observe(db, task, row, items, *, now):
    for item in items:
        if item.status == "ready" and item.issue["production_receipt"].get("verified_source"):
            if not material_snapshot(db, task, row, item.material):
                item.status = "invalidated"
                buffer.record_shortage(db, task.tenant_id, task.id, "READY_BUFFER_MATERIALS_CHANGED", stage="materials", now=now)
            continue
        if item.status != "preparing":
            continue
        receipt = item.issue["production_receipt"]
        if receipt["kind"] == "video":
            job = db.get(AgentRunOrm, receipt["run_id"])
        elif receipt.get("media_job_id"):
            job = db.get(MediaGenerationJobOrm, receipt["media_job_id"])
        else:
            job = None
        if job and job.status in {"failed", "cancelled"}:
            item.status = "invalidated"
            code = job.error_code or "READY_BUFFER_PRODUCTION_FAILED"
            buffer.record_shortage(db, task.tenant_id, task.id, code,
                                   stage=shortage_stage(code), now=now)
            return False
        if not material_snapshot(db, task, row, item.material):
            item.status = "invalidated"
            buffer.record_shortage(db, task.tenant_id, task.id, "READY_BUFFER_MATERIALS_CHANGED", stage="materials", now=now)
            continue
        if not job or job.status in {"completed", "awaiting_review"}:
            buffer.register_ready(db, task.tenant_id, task.id, item.id)
    return True


def prepare_finished_drafts(db, task_id, tenant_id):
    """Draft preparation commits through the ordinary video editor, outside the schedule lock."""
    from postbridge.services.video_auto_publication import prepare_auto_posts

    task = db.get(AgentTaskOrm, task_id)
    if not task or task.tenant_id != tenant_id or task.status != "active" or task.mode != "video_autopilot":
        return
    row = buffer._buffer(db, task)
    if not row:
        return
    items = buffer._eligible(db, row, buffer._policy(task, row))
    for item in items:
        if item.status == "preparing":
            run_id = item.issue["production_receipt"]["run_id"]
            run = db.get(AgentRunOrm, run_id)
            if run and run.status == "awaiting_review":
                try:
                    prepare_auto_posts(db, tenant_id, run_id)
                except PostbridgeError:
                    db.rollback()


def run_cycle(db, task_id, tenant_id, *, now=None, refill_ticket_id=None):
    from postbridge.services.material_mcp_context import has_mcp_refill

    current_task = db.get(AgentTaskOrm, task_id)
    current_row = buffer._buffer(db, current_task) if current_task and current_task.tenant_id == tenant_id else None
    from postbridge.services.prepared_video_stock import is_prepared, observe

    from postbridge.services import prepared_editorial_stock

    if prepared_editorial_stock.is_prepared(current_row):
        if refill_ticket_id is not None:
            return None
        now = now or datetime.now(UTC)
        task = _lock(db, task_id, tenant_id)
        row = buffer._buffer(db, task) if task else None
        if prepared_editorial_stock.is_prepared(row) and (not row.next_refill_at or utc(row.next_refill_at) <= now):
            release_id = prepared_editorial_stock.stage_or_observe(db, task, row, now)
            db.commit()
            return release_id
        return None
    if current_row and json.loads(current_task.task_config_json or "{}").get(prepared_editorial_stock.INTENT) is True:
        return None
    if is_prepared(current_row):
        if refill_ticket_id is None:
            now = now or datetime.now(UTC)
            task = _lock(db, task_id, tenant_id)
            row = buffer._buffer(db, task) if task else None
            if is_prepared(row) and (not row.next_refill_at or utc(row.next_refill_at) <= now):
                observe(db, task, row, now)
        return
    if has_mcp_refill(current_row):
        if refill_ticket_id:
            from postbridge.services.material_mcp_runs import process_ready_refill

            process_ready_refill(db, current_task, current_row, refill_ticket_id)
        return
    if refill_ticket_id:
        return
    now = now or datetime.now(UTC)
    task = _lock(db, task_id, tenant_id)
    row = buffer._buffer(db, task) if task else None
    if (not row or is_prepared(row) or prepared_editorial_stock.is_prepared(row)
            or has_mcp_refill(row) or (row.next_refill_at and utc(row.next_refill_at) > now)):
        return
    settings = buffer.ReadyBufferSettings.model_validate(row.settings)
    try:
        source, revision = configured_source(db, task, settings)
        source_id = source.id
        assert_production_route(db, task)
    except (PostbridgeError, httpx.HTTPError) as exc:
        code = getattr(exc, "code", "MATERIAL_AUTH_SERVICE_UNAVAILABLE")
        buffer.record_shortage(db, tenant_id, task_id, code, stage=shortage_stage(code), now=now)
        row.next_refill_at = now + REFILL_INTERVAL
        db.commit()
        return
    policy = buffer._policy(task, row)
    items = buffer._eligible(db, row, policy)
    if not _observe(db, task, row, items, now=now):
        row.next_refill_at = now + REFILL_LEASE
        db.commit()
        return
    items = [item for item in items if item.status != "invalidated"]
    _start_one(db, task, row, settings, items)
    if sum(item.status != "invalidated" for item in items) >= settings.horizon:
        row.next_refill_at = now + REFILL_INTERVAL
        db.commit()
        return
    editorial = task.mode != "video_autopilot"
    lease = now + REFILL_LEASE
    row.next_refill_at = lease
    used = set(db.scalars(select(ReadyReleaseOrm.material["evidence_id"].as_string()).where(
        ReadyReleaseOrm.task_id == task_id)))
    db.commit()
    probes = list(dict.fromkeys(settings.sources))[:settings.max_attempts]
    source_failure = None
    search_audit = {}
    try:
        verified, attempts = material_selections.verify_for_buffer(db, tenant_id, source_id, probes,
                                                                  consumer_id=task_id, used_selection_ids=used,
                                                                  image_only=editorial, search_audit=search_audit)
    except (PostbridgeError, httpx.HTTPError) as exc:
        db.rollback()
        verified, attempts = None, 0
        source_failure = getattr(exc, "code", "MATERIAL_AUTH_SERVICE_UNAVAILABLE")
    db.commit()
    task = _lock(db, task_id, tenant_id)
    row = buffer._buffer(db, task) if task else None
    if not row or not row.next_refill_at or utc(row.next_refill_at) != lease or buffer._policy(task, row) != policy:
        return
    selected = None
    if verified:
        probe, snapshot = verified
        if snapshot["source_revision"] == revision:
            selected = buffer.VerifiedMaterials(asset_ids=[frame["asset_id"] for frame in snapshot["frames"]],
                                                evidence_id=snapshot["version"], fingerprint=snapshot["edition_key"])
    if source_failure:
        buffer.record_shortage(db, tenant_id, task_id, source_failure,
                               stage=shortage_stage(source_failure),
                               now=now)
    else:
        buffer.refill(db, tenant_id, task_id, lambda probe: [selected] if selected and probe == verified[0] else [], now=now)
        if row.last_shortage and row.last_shortage["stage"] == "materials":
            row.last_shortage = {**row.last_shortage, "attempts": attempts,
                                 "code": search_audit.get("reason", row.last_shortage["code"])}
            if next_read := search_audit.get("next_read_at_ms"):
                row.last_shortage = {**row.last_shortage, "next_read_at_ms": next_read}
    _start_one(db, task, row, settings, buffer._eligible(db, row, policy))
    _observe(db, task, row, buffer._eligible(db, row, policy), now=now)
    row.next_refill_at = now + REFILL_INTERVAL
    db.commit()
