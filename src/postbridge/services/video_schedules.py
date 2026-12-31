"""Video templates and durable occurrences on the existing agent scheduler."""
from datetime import UTC, datetime, timedelta
import json
import hashlib
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from postbridge.agent.scheduling import next_run_at_from_cron
from postbridge.config import get_settings
from postbridge.models.domain import (AgentRunOrm, AgentTaskOrm, ChannelOrm, TenantOrm,
    VideoAgentExecutionOrm, VideoProductionJobOrm, VideoRevisionOrm)
from postbridge.services.video_media import video_error
from postbridge.services.video_studio import VideoCreate, VideoScene, _check_assets, capabilities, require_enabled, require_video_generation_profile
from postbridge.services.video_batches import ProjectBatchCreate, VoiceChoice


from postbridge.services.video_auto_publication import AutoPublicationPolicy


class VideoTaskConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9:_-]+$")
    video: VideoCreate
    count: int = Field(default=1, ge=1, le=5)
    variants: list[VoiceChoice] = Field(default_factory=list, max_length=6)
    max_units_per_run: int | None = Field(default=None, ge=1, le=100_000_000)
    max_units_per_month: int | None = Field(default=None, ge=1, le=100_000_000)
    notify: bool = True
    production_lead_minutes: int | None = Field(default=None, ge=5, le=1440)
    auto_publication: AutoPublicationPolicy | None = None
    material_source_task_id: str | None = Field(default=None, pattern=r"^[a-f0-9-]{36}$")
    material_folder: str | None = Field(default=None, max_length=120)
    material_limit: int = Field(default=6, ge=1, le=8)


class VideoScheduleEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    goal_text: str = Field(min_length=1, max_length=4000)
    schedule_cron: str | None = Field(default=None, max_length=128)
    timezone: str = Field(min_length=1, max_length=64)
    task_config: dict
    created_by: str = Field(min_length=1, max_length=128)


def schedule_payload(task):
    return {key: getattr(task, key) for key in ("id", "channel_id", "mode", "status", "goal_text",
        "schedule_cron", "timezone", "next_run_at", "last_run_at", "created_by")} | {
        "task_config": json.loads(task.task_config_json), "template_hash": template_hash(task)}


def utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def validate_template(config, goal_text):
    try:
        value = VideoTaskConfig.model_validate(config)
        if value.material_folder is not None and (value.video.mode != "autopilot" or value.video.scenes):
            raise ValueError("A dynamic folder requires autopilot without fixed materials")
        if value.material_source_task_id is not None:
            UUID(value.material_source_task_id)
            if (value.material_folder is not None or value.video.mode != "autopilot" or value.video.scenes
                    or value.count != 1 or value.video.generated_visuals != "images"):
                raise ValueError("A material source makes one original from the verified stills")
        if value.auto_publication and value.auto_publication.language_bridge_ids:
            languages = {value.video.language, *(v.language for v in value.variants)}
            if not languages.issubset(value.auto_publication.language_bridge_ids):
                raise ValueError("Choose destinations for every generated language")
        if value.video.billing_reservation_id or value.video.billing_budget_units or value.video.brief != goal_text:
            raise ValueError("Template contains internal billing data or a different task")
        if value.video.mode == "manual" and not value.video.scenes:
            raise ValueError("Manual templates need materials")
        ProjectBatchCreate(request_key=value.request_key, video=value.video, count=value.count, variants=value.variants)
        return value
    except (ValidationError, ValueError) as exc:
        raise video_error("VIDEO_SCHEDULE_INVALID", "Check the video task, materials and budget settings") from exc


def next_production_at(cron, timezone, config, base=None):
    if not cron or config.production_lead_minutes is None:
        return next_run_at_from_cron(cron, base=base, timezone=timezone)
    from croniter import croniter
    lead = timedelta(minutes=config.production_lead_minutes)
    after = utc(base or datetime.now(UTC)) + lead
    zone = ZoneInfo(timezone)
    # Iterate literal wall-clock slots, then resolve to UTC explicitly. A
    # spring gap must not silently move publication to another local time.
    iterator = croniter(cron, after.astimezone(zone).replace(tzinfo=None))
    for _ in range(2880):
        wall = iterator.get_next(datetime)
        instant = wall.replace(tzinfo=zone, fold=0).astimezone(UTC)
        if instant.astimezone(zone).replace(tzinfo=None) != wall:
            continue  # Spring gap: that local time does not exist.
        if instant > after:
            return instant - lead  # Fall overlap uses its first occurrence only.
    raise video_error("VIDEO_SCHEDULE_INVALID", "Choose a schedule with a valid local publication time")


def create_video_agent_task(session, *, tenant_id, channel_id, goal_text, schedule_cron, timezone,
                            task_config, created_by, autonomy_mode, max_candidates_per_run):
    require_enabled()
    config = validate_template(task_config, goal_text)
    if get_settings().postbridge_app_mode != "saas":
        require_video_generation_profile(config.video.generation_profile)
    if autonomy_mode != "draft_approval" or max_candidates_per_run != 1:
        raise video_error("VIDEO_SCHEDULE_INVALID", "Video tasks create one bounded draft batch per run")
    if not capabilities()["supports_schedules"]:
        raise video_error("VIDEO_SCHEDULE_UNAVAILABLE", "Video scheduling is not configured")
    if config.video.mode == "autopilot" and not capabilities()["autopilot_enabled"]:
        raise video_error("VIDEO_AUTOPILOT_UNAVAILABLE", "Video autopilot is not configured")
    if (config.variants or config.video.narration_enabled) and not capabilities()["speech_enabled"]:
        raise video_error("VIDEO_SPEECH_UNAVAILABLE", "Speech generation is not configured")
    if (config.video.generated_visuals == "video" or any(s.regenerate_video or not s.asset_id and s.generation_kind == "video" for s in config.video.scenes)) and not capabilities()["video_generation_enabled"]:
        raise video_error("VIDEO_GENERATION_UNAVAILABLE", "AI video generation is not configured")
    try:
        from croniter import croniter
        ZoneInfo(timezone or "UTC")
        if schedule_cron and (len(schedule_cron.split()) != 5 or not croniter.is_valid(schedule_cron)):
            raise ValueError("Invalid cron")
        next_run = next_production_at(schedule_cron, timezone, config)
    except (ImportError, ValueError, KeyError, ZoneInfoNotFoundError) as exc:
        raise video_error("VIDEO_SCHEDULE_INVALID", "Choose a valid schedule and timezone") from exc
    channel = session.get(ChannelOrm, channel_id)
    if channel is None or channel.tenant_id != tenant_id or channel.platform != "postbridge":
        raise video_error("VIDEO_SCHEDULE_CONTEXT_INVALID", "Choose a Postbridge editorial context")
    session.scalar(select(TenantOrm).where(TenantOrm.id == tenant_id).with_for_update())
    if config.material_source_task_id:
        from postbridge.services.material_selections import source_task
        source_task(session, tenant_id, config.material_source_task_id)
    _check_assets(session, tenant_id, [scene.model_dump() for scene in config.video.scenes])
    task_id = str(uuid5(NAMESPACE_URL, f"postbridge-video-task:{tenant_id}:{config.request_key}"))
    existing = session.get(AgentTaskOrm, task_id)
    canonical = config.model_dump()
    if existing:
        if (existing.goal_text != goal_text or VideoTaskConfig.model_validate_json(existing.task_config_json).model_dump() != canonical
                or existing.channel_id != channel_id or existing.schedule_cron != schedule_cron
                or existing.timezone != (timezone or "UTC") or existing.created_by != created_by):
            raise video_error("VIDEO_REQUEST_CONFLICT", "This schedule request has different settings")
        return existing
    row = AgentTaskOrm(id=task_id, tenant_id=tenant_id, channel_id=channel_id, mode="video_autopilot",
        goal_text=goal_text, schedule_cron=schedule_cron, timezone=timezone or "UTC", max_candidates_per_run=1,
        autonomy_mode="draft_approval", task_config_json=json.dumps(canonical), created_by=created_by,
        status="active", next_run_at=next_run)
    session.add(row)
    session.flush()
    if config.auto_publication:
        from types import SimpleNamespace
        from postbridge.services.video_auto_publication import assert_policy
        assert_policy(session, tenant_id, SimpleNamespace(task_id=row.id, input_snapshot={
            "auto_publication": config.auto_publication.model_dump(), "created_by": created_by}))
    return row


def template_hash(task):
    values = {key: getattr(task, key) for key in ("channel_id", "goal_text", "schedule_cron", "timezone", "status")}
    values["config"] = json.loads(task.task_config_json or "{}")
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def update_video_agent_task(session, *, tenant_id, task_id, expected_hash, goal_text,
                            schedule_cron, timezone, task_config, created_by):
    require_enabled()
    task = session.scalar(select(AgentTaskOrm).where(AgentTaskOrm.id == task_id,
        AgentTaskOrm.tenant_id == tenant_id).with_for_update().execution_options(populate_existing=True))
    if not task or task.mode != "video_autopilot" or task.status == "archived":
        raise video_error("VIDEO_SCHEDULE_NOT_FOUND", "Video task not found")
    if task.created_by != created_by:
        raise video_error("VIDEO_SCHEDULE_ACTOR_REVOKED", "Only the schedule owner can edit its template")
    stored = json.loads(task.task_config_json)
    incoming_video = task_config.get("video")
    if isinstance(incoming_video, dict):
        retained = {
            key: stored["video"][key] for key in ("generation_profile", "storyboard_scene_count", "outro")
            if key not in incoming_video and stored.get("video", {}).get(key) is not None
        }
        if incoming_video.get("mode") != "autopilot":
            retained.pop("storyboard_scene_count", None)
        if retained:
            task_config = {**task_config, "video": {**retained, **incoming_video}}
    incoming_policy = task_config.get("auto_publication")
    prior_copy = (stored.get("auto_publication") or {}).get("copy")
    if prior_copy is not None and isinstance(incoming_policy, dict) and "copy" not in incoming_policy:
        task_config = {**task_config, "auto_publication": {**incoming_policy, "copy": prior_copy}}
    config = validate_template(task_config, goal_text)
    canonical = config.model_dump()
    same = (task.goal_text == goal_text and task.schedule_cron == schedule_cron
        and task.timezone == timezone and stored == canonical)
    if same:
        return task  # Lost acknowledgement of this exact edit.
    if template_hash(task) != expected_hash:
        raise video_error("VIDEO_VERSION_CONFLICT", "This schedule changed; reload before editing")
    if get_settings().postbridge_app_mode != "saas":
        require_video_generation_profile(config.video.generation_profile)
    # Reuse creation validation without creating a second schedule or changing its owner.
    from croniter import croniter
    try:
        ZoneInfo(timezone)
        if schedule_cron and (len(schedule_cron.split()) != 5 or not croniter.is_valid(schedule_cron)):
            raise ValueError("Invalid cron")
        next_run = next_production_at(schedule_cron, timezone, config)
    except (ValueError, KeyError, ZoneInfoNotFoundError) as exc:
        raise video_error("VIDEO_SCHEDULE_INVALID", "Choose a valid schedule and timezone") from exc
    if config.material_source_task_id:
        from postbridge.services.material_selections import source_task
        source_task(session, tenant_id, config.material_source_task_id)
    _check_assets(session, tenant_id, [s.model_dump() for s in config.video.scenes])
    task.goal_text, task.schedule_cron, task.timezone = goal_text, schedule_cron, timezone
    task.task_config_json = json.dumps(canonical)
    task.next_run_at = next_run if task.status == "active" else None
    session.flush()
    if config.auto_publication:
        from postbridge.services.video_auto_publication import schedule_bridges
        available = {b['id']: b for b in schedule_bridges(session, tenant_id, task.channel_id)['items']}
        if any(key not in available or available[key]['settings_hash'] != config.auto_publication.expected_bridges[key]
               for key in config.auto_publication.bridge_ids):
            raise video_error('VIDEO_BRIDGE_CHANGED', 'Review automatic publication after changing a bridge')
    return task


def folder_scenes(session, tenant_id, config):
    from postbridge.models.domain import MediaAssetOrm, VideoMaterialOrm
    assets = session.scalars(select(MediaAssetOrm).join(VideoMaterialOrm,
        VideoMaterialOrm.asset_id == MediaAssetOrm.id).where(VideoMaterialOrm.tenant_id == tenant_id,
        MediaAssetOrm.tenant_id == tenant_id, VideoMaterialOrm.folder == config.material_folder)
        .order_by(MediaAssetOrm.created_at.desc(), MediaAssetOrm.id.asc()).limit(config.material_limit)).all()
    return [{"asset_id": asset.id, "duration_seconds": 5, "caption": ""} for asset in assets]


def enqueue_video_agent_run(session, *, tenant_id, task_id, occurrence_key=None, scheduled=False, now=None,
                            buffer_material=None, prepared_actor=None):
    if not get_settings().video_studio_enabled and scheduled:
        return None
    require_enabled()
    now = now or datetime.now(UTC)
    task = session.scalar(select(AgentTaskOrm).where(AgentTaskOrm.id == task_id,
        AgentTaskOrm.tenant_id == tenant_id).with_for_update().execution_options(populate_existing=True))
    if task is None or task.mode != "video_autopilot" or task.status == "archived":
        raise video_error("VIDEO_SCHEDULE_NOT_FOUND", "Video task not found")
    if scheduled and (task.status != "active" or task.next_run_at is None or utc(task.next_run_at) > now):
        return None
    if prepared_actor is not None:
        from postbridge.services.prepared_video_stock import prepare_authorized

        if scheduled or buffer_material is not None:
            raise video_error("VIDEO_REQUEST_CONFLICT", "Prepared video requires its own manual request")
        prepare_authorized(task, prepared_actor, occurrence_key)
    if buffer_material is not None:
        if scheduled or task.status != "active":
            return None
        key = f"buffer:{occurrence_key}"
    else:
        key = f"slot:{utc(task.next_run_at).isoformat()}" if scheduled else f"manual:{occurrence_key or uuid4()}"
    if len(key) > 80:
        raise video_error("VIDEO_SCHEDULE_INVALID", "Run request key is too long")
    run_id = str(uuid5(NAMESPACE_URL, f"postbridge-video-run:{task.id}:{key}"))
    previous = session.get(AgentRunOrm, run_id)
    if previous:
        execution = session.get(VideoAgentExecutionOrm, run_id)
        was_prepared = bool(execution and execution.input_snapshot.get("ready_buffer_source_mode") == "prepared_video")
        if was_prepared != (prepared_actor is not None):
            raise video_error("VIDEO_REQUEST_CONFLICT", "This run request has a different purpose")
        if was_prepared and execution.input_snapshot.get("created_by") != prepared_actor:
            raise video_error("VIDEO_REQUEST_CONFLICT", "This preparation belongs to the original schedule owner")
        return previous
    config = validate_template(json.loads(task.task_config_json), task.goal_text)
    if scheduled:
        from postbridge.services.ready_release_buffer import enabled
        if enabled(session, task):
            from postbridge.services.ready_release_handoff import use_due_video_buffer
            return use_due_video_buffer(session, task, config, now=now)
    active = session.scalar(select(AgentRunOrm.id).where(AgentRunOrm.agent_task_id == task.id,
        AgentRunOrm.status.in_(["queued", "running"])).limit(1))
    if prepared_actor is not None:
        from postbridge.services.prepared_video_stock import reserve_stock

        if active:
            raise video_error("VIDEO_SCHEDULE_OVERLAP", "Wait for the current video run to finish")
        prepared = reserve_stock(session, task, run_id)
    else:
        prepared = {}
    if active and buffer_material is not None:
        return None
    run = AgentRunOrm(id=run_id, tenant_id=tenant_id, channel_id=task.channel_id, agent_task_id=task.id,
        graph_name="video_autopilot", trigger_type="scheduled" if scheduled or buffer_material is not None else "manual",
        user_request=task.goal_text, status="cancelled" if active else "queued",
        completed_at=now if active else None, error_code="VIDEO_SCHEDULE_OVERLAP" if active else None)
    session.add(run)
    session.flush()
    production = config.video.model_dump(exclude={"billing_reservation_id", "billing_budget_units"})
    if config.material_folder is not None:
        production["scenes"] = folder_scenes(session, tenant_id, config)
        if not production["scenes"] and not active:
            run.status, run.error_code, run.completed_at = "failed", "VIDEO_FOLDER_EMPTY", now
    selection = None
    if buffer_material is not None:
        selection = buffer_material
        production["scenes"] = [{"asset_id": frame["asset_id"], "duration_seconds": 5, "caption": ""}
                                for frame in selection["frames"]]
    elif config.material_source_task_id and run.status == "queued":
        from postbridge.domain.errors import PostbridgeError
        from postbridge.services.material_selections import claim
        try:
            selection = claim(session, tenant_id, config.material_source_task_id, task.id, run.id, for_video=True)
            production["scenes"] = [{"asset_id": frame["asset_id"], "duration_seconds": 5, "caption": ""}
                                    for frame in selection["frames"]]
        except PostbridgeError as exc:
            run.status, run.error_code, run.error_message, run.completed_at = "failed", exc.code, exc.message, now
    production["request_key"] = f"agent-video:{run_id}"
    publish_at = None
    if config.production_lead_minutes and buffer_material is None and not prepared:
        slot = utc(task.next_run_at) if scheduled else now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        publish_at = slot + timedelta(minutes=config.production_lead_minutes)
        if publish_at <= now and not active:
            run.status, run.error_code, run.completed_at = "failed", "VIDEO_DELIVERY_MISSED", now

    platform_policy = {}
    if get_settings().postbridge_app_mode == "saas" and run.status == "queued":
        from postbridge.services.video_generation_mode import generation_needs

        production.pop("generation_profile", None)
        effective_video = config.video.model_copy(update={
            "scenes": [VideoScene.model_validate(scene) for scene in production["scenes"]],
        })
        if any(generation_needs(effective_video, material_selection=selection, variants=config.variants)):
            platform_policy = {"media_generation_mode_required": True, "platform_generation_policy": 1}

    session.add(VideoAgentExecutionOrm(id=run_id, tenant_id=tenant_id, task_id=task.id, occurrence_key=key,
        input_snapshot={"video": production, "created_by": task.created_by,
            "count": config.count, "variants": [v.model_dump() for v in config.variants],
            "max_units_per_run": config.max_units_per_run, "max_units_per_month": config.max_units_per_month,
            "notify": config.notify if buffer_material is None and not prepared else False, "timezone": task.timezone,
            "publish_at": publish_at.isoformat() if publish_at else None,
            "production_lead_minutes": config.production_lead_minutes,
            "material_folder": config.material_folder,
            **({"material_selection": selection} if selection else {}),
            **({"ready_buffer_preparation": True, "ready_buffer_release_id": occurrence_key}
               if buffer_material is not None else {}),
            **prepared,
            "auto_publication": config.auto_publication.model_dump() if config.auto_publication else None,
            **platform_policy,
        }, notification_acknowledged=1 if active else 0))
    if buffer_material is None:
        task.last_run_at = now
    if scheduled:
        # Advance from now: missed occurrences never produce a catch-up spending burst.
        task.next_run_at = next_production_at(task.schedule_cron, task.timezone, config, base=now)
    session.flush()
    return run


def video_execution_payload(session, run):
    execution = session.get(VideoAgentExecutionOrm, run.id)
    if execution is None:
        return None
    result = {"project_id": execution.project_id, "batch_id": execution.batch_id, "task_id": execution.task_id,
            "occurrence_key": execution.occurrence_key, "input_snapshot": execution.input_snapshot,
            "auto_publication": execution.publication_json or {}}
    if execution.batch_id:
        from postbridge.services.video_batches import get_batch
        result["batch"] = get_batch(session, execution.tenant_id, execution.batch_id)
    return result


def synchronize_video_agent_runs(session):
    from sqlalchemy import or_
    from postbridge.models.domain import VideoBatchOrm, VideoBatchItemOrm
    rows = session.execute(select(VideoAgentExecutionOrm, AgentRunOrm).join(AgentRunOrm,
        VideoAgentExecutionOrm.id == AgentRunOrm.id).where(or_(VideoAgentExecutionOrm.project_id.is_not(None), VideoAgentExecutionOrm.batch_id.is_not(None)),
        AgentRunOrm.status.in_(["queued", "running"])).with_for_update()).all()
    for execution, run in rows:
        if execution.batch_id:
            batch = session.get(VideoBatchOrm, execution.batch_id)
            first = session.scalar(select(VideoBatchItemOrm).where(VideoBatchItemOrm.batch_id == execution.batch_id)
                .order_by(VideoBatchItemOrm.position).limit(1))
            execution.project_id = first.project_id if first else None
            if batch.status in {"queued", "running"}:
                continue
            run.status = "awaiting_review" if batch.status == "succeeded" else batch.status
            run.completed_at, run.error_code = datetime.now(UTC), batch.error_code
            run.trace_json = json.dumps({"result": {"video_batch_id": batch.id,
                "video_project_id": execution.project_id, "status": batch.status}, "trace": [], "tool_summary": {}})
            run.token_usage_json = "{}"
            continue
        revision = session.scalar(select(VideoRevisionOrm).where(VideoRevisionOrm.project_id == execution.project_id,
            VideoRevisionOrm.request_key == execution.input_snapshot["video"]["request_key"]))
        job = session.scalar(select(VideoProductionJobOrm).where(VideoProductionJobOrm.revision_id == revision.id)) if revision else None
        if job is None or job.status in {"queued", "running"}:
            continue
        run.status = "awaiting_review" if job.status == "succeeded" else job.status
        run.completed_at = datetime.now(UTC)
        run.error_code = job.error_code
        steps = (job.progress_json or {}).get("steps", {})
        if job.error_code == "VIDEO_AI_INVALID_STORYBOARD":
            run.error_message = (steps.get("storyboard:retry") or steps.get("storyboard") or {}).get("diagnostic")
        run.trace_json = json.dumps({"result": {"video_project_id": execution.project_id,
            "video_version": revision.version, "status": job.status}, "trace": [], "tool_summary": {}})
        # Generation charges belong only to the video ledger, never the generic agent usage event.
        run.token_usage_json = "{}"
    session.flush()
