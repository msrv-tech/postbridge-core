"""Prepare the original editorial draft once for the next exact occurrence."""

import json
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select

from postbridge.agent.storage import resolve_agent_policy, resolve_agent_workspace_policy
from postbridge.config import get_settings
from postbridge.domain.errors import PostbridgeError
from postbridge.models.domain import ContentItemOrm, MediaGenerationJobOrm
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.services import editorial_media, ready_release_buffer as buffer
from postbridge.services.video_publication import fingerprint
from postbridge.services.video_schedules import utc

MODE = "prepared_editorial"
INTENT = "prepare_original_editorial"
POLL = timedelta(minutes=1)


def is_prepared(row):
    return row is not None and row.settings.get("source_mode") == MODE


def validate_schedule(db, task, *, managed_output=None, actor_verified=False, allow_paused=False):
    config = json.loads(task.task_config_json or "{}")
    if (get_settings().postbridge_app_mode != "saas" or task.mode != "topic_scout" or task.content_item_id
            or task.max_candidates_per_run != 1 or config.get(INTENT) is not True
            or config.get("search_image_mode") != "generate" or config.get("materials")
            or config.get("editorial_photo") or "research" in config):
        raise buffer._error("ORIGINAL_EDITORIAL_REQUIRED", "Choose a hosted original editorial schedule with one generated image")
    route = editorial_media._reviewed_route if actor_verified else editorial_media._route
    _, _, target = route(db, task, allow_paused=True) if allow_paused else route(db, task)
    from postbridge.services import editorial_fiction

    if managed_output:
        from postbridge.integrations.telegram.publisher import MAX_NATIVE_ARTICLE_ATTACHMENTS

        if (editorial_fiction.KEY in config or target.platform != "telegram"
                or managed_output.max_images > MAX_NATIVE_ARTICLE_ATTACHMENTS):
            raise buffer._error("CONSENT_REQUIRED", "Choose an image count supported by the reviewed native bridge")
    if editorial_fiction.KEY in config:
        editorial_fiction.from_config(config)
        if (target.platform not in editorial_fiction.PUBLISHERS_WITH_EXACT_CAPTIONS
                or config.get("seed_urls") or config.get("require_source_approval")):
            raise editorial_fiction.failure("REVIEW_REQUIRED", "Use a reviewed bridge supporting the exact fiction caption")


def scheduled_for(task):
    return utc(task.next_run_at).isoformat() if task.next_run_at else None


def matches_slot(item, slot):
    return item.material.get("scheduled_for") == slot


def legacy_occurrence(tenant_id, task_id, slot):
    key = fingerprint([MODE, tenant_id, task_id, slot])
    return key, str(uuid5(NAMESPACE_URL, f"postbridge:{key}"))


def withdrawal_for_slot(db, tenant_id, task_id, slot):
    _, release_id = legacy_occurrence(tenant_id, task_id, slot)
    issue = db.scalar(select(ReadyReleaseOrm.issue).where(
        ReadyReleaseOrm.id == release_id, ReadyReleaseOrm.task_id == task_id, ReadyReleaseOrm.status == "withdrawn",
    ))
    return issue["withdrawal_outcome"] if issue else None


def occurrence(db, tenant_id, task_id, slot):
    key, slot_id = legacy_occurrence(tenant_id, task_id, slot)
    if withdrawal_for_slot(db, tenant_id, task_id, slot):
        key = fingerprint([MODE, key, "replacement"])
        slot_id = str(uuid5(NAMESPACE_URL, f"postbridge:{key}"))
    return key, slot_id


def stage_or_observe(db, task, row, now):
    if not task.next_run_at:
        return None
    due = utc(task.next_run_at)
    row.next_refill_at = now + POLL
    prior = buffer._eligible(db, row, buffer._policy(task, row))
    for item in prior:
        if not matches_slot(item, due.isoformat()):
            item.status = "invalidated"
    if due <= now:
        return None
    opens_at = due - timedelta(minutes=row.settings["lead_minutes"])
    if opens_at > now:
        row.next_refill_at = opens_at
        return None
    occurrence_key, slot_key = occurrence(db, task.tenant_id, task.id, due.isoformat())
    item = db.get(ReadyReleaseOrm, slot_key)
    policy = buffer._policy(task, row)
    if item is None:
        item = ReadyReleaseOrm(id=slot_key, task_id=task.id, policy_hash=policy, material_fingerprint=occurrence_key,
            material={"source_mode": MODE, "scheduled_for": due.isoformat(), "asset_ids": []},
            issue={"production_receipt": {"kind": "editorial"}}, status="preparing")
        db.add(item)
        buffer._update_status(db, row, "READY_BUFFER_PRODUCTION_PENDING", stage="production",
                              attempts=0, slots_missing=1, now=now)
        return None if row.settings.get("managed_output") else item.id
    if item.policy_hash != policy or item.status not in {"preparing", "ready"}:
        buffer._update_status(db, row, "READY_BUFFER_POLICY_CHANGED", stage="approval",
                              attempts=0, slots_missing=1, now=now)
        return None
    if item.status == "ready":
        receipt = item.issue["production_receipt"]
        if not receipt.get("producer_artifact_sha256") or item.issue.get("producer_acknowledged") is True:
            row.next_refill_at = due
        return None
    receipt = item.issue["production_receipt"]
    if row.settings.get("managed_output"):
        return None
    if not receipt.get("run_id"):
        return item.id
    if (receipt.get("media_job_id") or receipt.get("fiction")) and buffer.register_ready(
            db, task.tenant_id, task.id, item.id, ready_before=due):
        row.next_refill_at = due
    elif receipt.get("diagnostic"):
        buffer._update_status(db, row, receipt["diagnostic"], stage="production",
                              attempts=0, slots_missing=1, now=now)
    return None


def acquire(db, task, release_id):
    """Repeated queue messages may claim an unstarted occurrence, never resume its inference."""
    item = db.get(ReadyReleaseOrm, release_id)
    row = buffer._buffer(db, task) if task.status == "active" else None
    if not is_prepared(row) or row.settings.get("managed_output") or not item or item.task_id != task.id:
        return None
    policy = buffer._policy(task, row)
    try:
        # Current SaaS actor check before taking the task row lock.
        validate_schedule(db, task)
    except PostbridgeError:
        return None
    task = buffer._task(db, task.tenant_id, task.id, lock=True)
    row = buffer._buffer(db, task)
    item = db.get(ReadyReleaseOrm, release_id, populate_existing=True)
    if (task.status != "active" or not is_prepared(row) or buffer._policy(task, row) != policy
            or not item or item.policy_hash != policy or item.status != "preparing"
            or item.issue["production_receipt"].get("run_id") or not task.next_run_at
            or not matches_slot(item, scheduled_for(task)) or utc(task.next_run_at) <= datetime.now(UTC)):
        return None
    return item


def editorial_policy_is_current(db, task, receipt):
    context = {"tenant_id": task.tenant_id, "channel_id": task.channel_id}
    _, policy = resolve_agent_policy(db, **context, mode=task.autonomy_mode)
    _, workspace_policy = resolve_agent_workspace_policy(db, **context)
    return receipt.get("editorial_policy_hash") == fingerprint([policy, workspace_policy])


def record_run(db, item, run_id, *, policy, workspace_policy):
    item.issue = {"production_receipt": {"kind": "editorial", "run_id": run_id,
        "editorial_policy_hash": fingerprint([policy, workspace_policy])}}
    db.commit()


def bind_draft(db, task_id, release_id, result):
    item = db.get(ReadyReleaseOrm, release_id, populate_existing=True)
    receipt = item.issue["production_receipt"]
    if item.task_id != task_id or receipt.get("run_id") != result.get("agent_run_id"):
        return
    generated = result.get("auto_materialized") or []
    if (len(generated) != 1 or result["status"] != "completed" or result.get("usage_pending")
            or generated[0].get("publication_plan_id") or generated[0].get("publication_target_ids")
            or generated[0].get("materialization") != "created_editorial_draft_content_item"
            or not generated[0].get("media_generation_job_id")):
        diagnostic = result.get("error_code") or "EDITORIAL_MEDIA_DRAFT_REQUIRED"
        if result.get("review_items") or result.get("source_package_review_items"):
            diagnostic = "EDITORIAL_MEDIA_REVIEW_REQUIRED"
        if result.get("usage_pending"):
            diagnostic = "READY_BUFFER_USAGE_PENDING"
        item.issue = {"production_receipt": {**receipt, "diagnostic": diagnostic}}
        return
    draft = generated[0]
    content = db.get(ContentItemOrm, draft["content_item_id"])
    item.issue = {"production_receipt": {**receipt, "release_id": item.id,
        "content_item_id": draft["content_item_id"], "media_job_id": draft["media_generation_job_id"],
        "draft_hash": draft_hash(content)}}


def require_image_preparation(db, task, item, media_job_id):
    receipt = item.issue["production_receipt"]
    job = db.get(MediaGenerationJobOrm, media_job_id) if media_job_id else None
    if (not job or job.tenant_id != task.tenant_id or receipt.get("media_job_id") != job.id
            or receipt.get("content_item_id") != job.content_item_id or not task.next_run_at
            or not matches_slot(item, scheduled_for(task)) or utc(task.next_run_at) <= datetime.now(UTC)
            or not editorial_policy_is_current(db, task, receipt)):
        raise buffer._error("POLICY_CHANGED", "The image no longer belongs to the current editorial occurrence")
    validate_schedule(db, task)
    from postbridge.services import editorial_fiction

    if editorial_fiction.profile_for(task) is not None:
        raise editorial_fiction.failure("IMAGE_REVIEW_REQUIRED", "Fiction requires the previously reviewed still")
    content = db.get(ContentItemOrm, job.content_item_id, populate_existing=True)
    if not matches_draft(job, content, receipt):
        raise buffer._error("ISSUE_CHANGED", "The original editorial draft has changed")


def draft_hash(content):
    from postbridge.services.postbridge_workspace_content import _load_extra

    extra = _load_extra(content.body_structured_json)
    return fingerprint([content.title, content.body_markdown, extra.get("summary"), extra.get("cta"), extra.get("link_url")])


def matches_draft(job, content, receipt):
    return (content is not None and content.tenant_id == job.tenant_id and content.status == "draft"
            and receipt.get("draft_hash") == draft_hash(content))
