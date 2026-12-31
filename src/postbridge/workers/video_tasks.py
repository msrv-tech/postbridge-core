"""Durable, bounded montage jobs on a dedicated Celery queue."""

from datetime import UTC, datetime, timedelta
import logging
import math
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4, uuid5, NAMESPACE_URL

from sqlalchemy import or_, select, update

from postbridge.config import get_settings
from postbridge.db import SESSION_LOCAL
from postbridge.domain.errors import PostbridgeError
from postbridge.infrastructure.media_storage import copy_media_object_to_file, delete_media_object, upload_media_file
from postbridge.models.domain import MediaAssetOrm, VideoRevisionOrm, VideoProductionJobOrm
from postbridge.services.video_autopilot import WaitingForStoredImage
from postbridge.services.video_media import MAX_UPLOAD_BYTES, inspect_media, render_montage, video_error
from postbridge.services.video_generation import WaitingForVideo
from postbridge.services.video_image_generation import SETTLEMENT_PENDING, WaitingForImageReadback
from postbridge.services.video_openai_media import KIND as OPENAI_MEDIA_KIND
from postbridge.services.video_openai_media import SETTLEMENT_PENDING as OPENAI_SETTLEMENT_PENDING, WaitingForOpenAIMedia
from postbridge.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="postbridge.video.dispatch")
def dispatch_video_jobs():
    # Financial recovery continues after cancellation or disabling new production.
    with SESSION_LOCAL() as session:
        now = datetime.now(UTC)
        ids = session.scalars(select(VideoProductionJobOrm.id).where(VideoProductionJobOrm.status.in_(["cancelled", "failed"]),
            or_(VideoProductionJobOrm.progress_json["video_settlement_pending"].as_boolean().is_(True),
                VideoProductionJobOrm.progress_json[SETTLEMENT_PENDING].as_boolean().is_(True),
                VideoProductionJobOrm.progress_json[OPENAI_SETTLEMENT_PENDING].as_boolean().is_(True)),
            or_(VideoProductionJobOrm.lease_until.is_(None), VideoProductionJobOrm.lease_until < now)).limit(20)).all()
    for job_id in ids:
        celery_app.send_task("postbridge.video.settle_scenes", args=[job_id], queue="video")
    from postbridge.workers.video_batch_tasks import dispatch_video_batches
    dispatch_video_batches(SESSION_LOCAL)
    from postbridge.workers.video_schedule_tasks import dispatch_video_agent_executions
    dispatch_video_agent_executions(SESSION_LOCAL)
    if not get_settings().video_studio_enabled:
        return
    with SESSION_LOCAL() as session:
        now = datetime.now(UTC)
        # The database is the outbox. Broker failures leave jobs recoverable on the next tick.
        ids = session.scalars(select(VideoProductionJobOrm.id).where(
            or_((VideoProductionJobOrm.status == "queued") & or_(VideoProductionJobOrm.lease_until.is_(None), VideoProductionJobOrm.lease_until < now),
                (VideoProductionJobOrm.status == "running") & (VideoProductionJobOrm.lease_until < now))
        ).order_by(VideoProductionJobOrm.created_at).limit(20)).all()
    for job_id in ids:
        try:
            # send_task always uses the broker, even if the installation enables
            # eager execution for other tasks. Montage must stay off delivery workers.
            celery_app.send_task("postbridge.video.render", args=[job_id], queue="video")
        except Exception:
            logger.warning("Video job dispatch deferred: %s", job_id)
            break


@celery_app.task(name="postbridge.video.render", acks_late=True, reject_on_worker_lost=True,
                 soft_time_limit=2400, time_limit=2450)
def process_video_job(job_id: str):
    from postbridge.services.video_stage_recovery import RECOVERY, enroll_scheduled_job, recover_assembly, remember_assembly

    if not get_settings().video_studio_enabled:
        return
    now, token = datetime.now(UTC), str(uuid4())
    with SESSION_LOCAL() as session:
        job = session.scalar(select(VideoProductionJobOrm).where(VideoProductionJobOrm.id == job_id).with_for_update())
        if job is None or job.status in {"succeeded", "failed", "cancelled"}:
            return
        lease = job.lease_until
        if lease and lease.tzinfo is None:
            lease = lease.replace(tzinfo=UTC)
        if lease and lease >= now:
            return
        if job.attempts >= 3:
            job.status, job.stage, job.error_code = "failed", "failed", "VIDEO_ATTEMPT_LIMIT"
            job.completed_at = now
            session.commit()
            return
        job.status, job.stage, job.lease_token = "running", "preparing", token
        job.lease_until = now + timedelta(seconds=2500)
        revision = session.get(VideoRevisionOrm, job.revision_id)
        if not job.attempts:
            enroll_scheduled_job(session, job, revision)
        job.attempts += 1
        recovery = (job.progress_json or {}).get(RECOVERY) or {}
        assembly = recovery.get("assembly")
        resume_assembly = bool(assembly and assembly["revision_id"] == revision.id)
        scenes, tenant_id = [{**scene, "scene_id": scene.get("scene_id") or str(uuid5(NAMESPACE_URL, f"video:{revision.id}:scene:{index}"))}
            for index, scene in enumerate(revision.scenes)], job.tenant_id
        options = dict(revision.production_options or {})
        if "platform_media_generation" in (job.progress_json or {}):
            options["generation_profile"] = (job.progress_json["platform_media_generation"] or {}).get("generation_profile")
        revision_id = revision.id
        openai_started = any(step.get("kind") == OPENAI_MEDIA_KIND
                             for step in (job.progress_json or {}).get("steps", {}).values())
        from postbridge.models.domain import VideoProjectOrm
        brief = session.get(VideoProjectOrm, revision.project_id).brief
        session.commit()

    def set_stage(stage):
        with SESSION_LOCAL() as session:
            result = session.execute(update(VideoProductionJobOrm).where(
                VideoProductionJobOrm.id == job_id, VideoProductionJobOrm.status == "running",
                VideoProductionJobOrm.lease_token == token,
            ).values(stage=stage))
            session.commit()
            if not result.rowcount:
                raise InterruptedError("Job cancelled or superseded")

    uploaded_key = None
    preview_uploads = []
    try:
        with TemporaryDirectory(prefix="postbridge-video-") as tmp:
            directory, sources, speech_sources = Path(tmp), {}, {}
            def copy_sources(items):
                with SESSION_LOCAL() as session:
                    for asset_id in {scene.get("asset_id") for scene in items} - {None} - sources.keys():
                        asset = session.get(MediaAssetOrm, asset_id)
                        if asset is None or asset.tenant_id != tenant_id or asset.byte_size > MAX_UPLOAD_BYTES:
                            raise ValueError("Invalid source asset")
                        path = directory / f"source-{asset_id}"
                        copy_media_object_to_file(asset.object_key, path)
                        if path.stat().st_size > MAX_UPLOAD_BYTES:
                            raise ValueError("Source asset too large")
                        inspect_media(path)
                        sources[asset_id] = path
            if resume_assembly:
                scenes = assembly["scenes"]
            else:
                if (profile := options.get("generation_profile")) and not openai_started:
                    from postbridge.services.video_generation_profiles import GenerationProfile
                    from postbridge.services.video_studio import require_video_generation_profile

                    choice = GenerationProfile.model_validate(profile)
                    if any(stage.provider == "openai" for stage in (choice.image, choice.speech) if stage):
                        from postbridge.services.video_openai_media import require_hosted_scope

                        with SESSION_LOCAL() as scope_db:
                            require_hosted_scope(scope_db, tenant_id, revision_id, get_settings())
                    require_video_generation_profile(choice, check_gateway=True)
                copy_sources(scenes)
                paid_engine = None
                generated = any(not s.get("asset_id") or s.get("regenerate_image") or s.get("regenerate_video") for s in scenes)
                if options.get("mode") == "autopilot" or options.get("narration_enabled") or generated:
                    from postbridge.services.video_autopilot import VideoAutopilot
                    paid_engine = VideoAutopilot(SESSION_LOCAL, job_id, token)
                    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
                        raise video_error("VIDEO_RENDERER_UNAVAILABLE", "Video processing is not configured")
                    # Verify canonical storage before the first paid generation.
                    probe = directory / "storage-probe.txt"
                    probe.write_bytes(b"video-ready")
                    probe_key = f"tenants/{tenant_id}/video-probes/{job_id}-{token}"
                    upload_media_file(probe_key, probe, "text/plain")
                    delete_media_object(probe_key)
                if options.get("mode") == "autopilot":
                    scenes = paid_engine.produce(
                        brief=brief, options=options, input_scenes=scenes, directory=directory, on_stage=set_stage)
                elif generated:
                    scenes = paid_engine.materialize(scenes, options=options, directory=directory, on_stage=set_stage)
                if options.get("narration_enabled"):
                    from postbridge.services.video_speech import produce_speech
                    scenes = produce_speech(paid_engine, scenes=scenes, options=options, directory=directory, on_stage=set_stage)
                if recovery:
                    with SESSION_LOCAL() as session:
                        remember_assembly(session, job_id, token, scenes)
            copy_sources(scenes)
            from postbridge.models.domain import VideoSpeechAssetOrm
            from postbridge.services.video_media import inspect_speech
            with SESSION_LOCAL() as session:
                for asset_id in {s.get("speech_asset_id") for s in scenes} - {None}:
                    speech = session.get(VideoSpeechAssetOrm, asset_id)
                    asset = session.get(MediaAssetOrm, asset_id)
                    if not speech or speech.tenant_id != tenant_id or not asset or asset.tenant_id != tenant_id:
                        raise video_error("VIDEO_SPEECH_ASSET_INVALID", "Speech asset is unavailable")
                    path = directory / f"audio-{asset_id}.wav"
                    copy_media_object_to_file(asset.object_key, path)
                    if inspect_speech(path) != speech.sample_count:
                        raise video_error("VIDEO_SPEECH_ASSET_INVALID", "Speech asset failed verification")
                    speech_sources[asset_id] = path
                    if speech.alignment_json is None:
                        from postbridge.services.video_subtitles import align_words
                        scene = next(s for s in scenes if s.get("speech_asset_id") == asset_id)
                        words = align_words(path, scene.get("narration_text", ""), options.get("language", "ru"))
                        if words:
                            speech.alignment_json = {"words": words, "method": "whisper-small-int8"}
                    if speech.alignment_json:
                        for scene in scenes:
                            if scene.get("speech_asset_id") == asset_id:
                                scene["speech_words"] = speech.alignment_json["words"]
                session.commit()
            output = render_montage(scenes, sources, directory, on_scene=lambda _index: set_stage("assembling"),
                                    speech_sources=speech_sources, options=options)
            set_stage("validating")
            duration = inspect_media(output)["duration_seconds"]
            if not math.isfinite(duration) or duration <= 0:
                raise video_error("VIDEO_INVALID_OUTPUT", "The assembled file has no measurable duration")
            from postbridge.services.video_media import _ffmpeg
            previews, elapsed = [], 0
            for index, scene in enumerate(scenes):
                at = elapsed + scene["duration_seconds"] / 2
                elapsed += scene["duration_seconds"]
                preview_identity = f"{job_id}:{token}" if recovery else job_id
                preview_id = str(uuid5(NAMESPACE_URL, f"video:{preview_identity}:preview:{index}"))
                preview_path = directory / f"preview-{index}.jpg"
                _ffmpeg(["-ss", str(at), "-protocol_whitelist", "file,pipe", "-format_whitelist", "mov", "-i", str(output),
                    "-vf", "scale=360:640", "-frames:v", "1", "-q:v", "4", "-threads", "1", "-filter_threads", "1", str(preview_path)])
                preview_key = f"tenants/{tenant_id}/media/{preview_id}.jpg"
                upload_media_file(preview_key, preview_path, "image/jpeg")
                preview_uploads.append(preview_key)
                previews.append({"asset_id": preview_id, "object_key": preview_key, "byte_size": preview_path.stat().st_size,
                    "at_seconds": round(at, 3), "scene_id": scene.get("scene_id"), "scene_number": index + 1})
            from postbridge.services.video_media import render_cover
            cover_path, cover_title = render_cover(scenes[0], sources[scenes[0]["asset_id"]], directory, options)
            # Free output artifacts are attempt-specific; a stale worker cannot overwrite the accepted cover.
            cover_id = str(uuid4())
            cover_key = f"tenants/{tenant_id}/media/{cover_id}.jpg"
            upload_media_file(cover_key, cover_path, "image/jpeg")
            preview_uploads.append(cover_key)
            cover = {"asset_id": cover_id, "object_key": cover_key, "byte_size": cover_path.stat().st_size, "title": cover_title}
            output_id = str(uuid4())
            uploaded_key = f"tenants/{tenant_id}/media/{output_id}.mp4"
            upload_media_file(uploaded_key, output, "video/mp4")
            with SESSION_LOCAL() as session:
                job = session.scalar(select(VideoProductionJobOrm).where(VideoProductionJobOrm.id == job_id).with_for_update())
                if job.status != "running" or job.lease_token != token:
                    raise InterruptedError("Job cancelled or superseded")
                for preview in [*previews, cover]:
                    if session.get(MediaAssetOrm, preview["asset_id"]) is None:
                        session.add(MediaAssetOrm(id=preview["asset_id"], tenant_id=tenant_id, object_key=preview["object_key"],
                            content_type="image/jpeg", byte_size=preview["byte_size"]))
                job.progress_json = {**(job.progress_json or {}), "scenes": scenes, "previews": previews, "cover": cover,
                                     "output_duration_seconds": duration}
                session.add(MediaAssetOrm(id=output_id, tenant_id=tenant_id, object_key=uploaded_key,
                                           content_type="video/mp4", byte_size=output.stat().st_size))
                session.flush()
                job.output_asset_id, job.status, job.stage = output_id, "succeeded", "ready"
                job.completed_at = datetime.now(UTC)
                session.commit()
                uploaded_key = None
    except (WaitingForVideo, WaitingForStoredImage, WaitingForImageReadback, WaitingForOpenAIMedia) as wait:
        with SESSION_LOCAL() as session:
            job = session.scalar(select(VideoProductionJobOrm).where(VideoProductionJobOrm.id == job_id).with_for_update())
            if job.status == "running" and job.lease_token == token:
                if isinstance(wait, (WaitingForVideo, WaitingForImageReadback, WaitingForOpenAIMedia)):
                    job.status = "queued"
                    if isinstance(wait, WaitingForVideo):
                        job.stage = "generating_video"
                    elif isinstance(wait, WaitingForOpenAIMedia) and wait.stage == "speech":
                        job.stage = "generating_speech"
                    else:
                        job.stage = "generating_images"
                    job.attempts = max(0, job.attempts - 1)
                elif job.attempts < 3:
                    job.status, job.stage = "queued", "generating_images"
                else:
                    job.status, job.stage, job.error_code = "failed", "failed", "VIDEO_IMAGE_STORAGE_UNAVAILABLE"
                    job.completed_at = datetime.now(UTC)
                job.lease_until = datetime.now(UTC) + timedelta(seconds=20)
                session.commit()
    except InterruptedError:
        pass
    except Exception as exc:
        code = exc.code if isinstance(exc, PostbridgeError) else "VIDEO_RENDER_FAILED"
        with SESSION_LOCAL() as session:
            job = session.scalar(select(VideoProductionJobOrm).where(
                VideoProductionJobOrm.id == job_id).with_for_update())
            if job and job.status == "running" and job.lease_token == token:
                now = datetime.now(UTC)
                if not recover_assembly(job, code, now):
                    job.status, job.stage, job.error_code, job.completed_at = "failed", "failed", code, now
                session.commit()
        logger.warning("Video assembly failed: %s (%s)", job_id, code)
    finally:
        for cleanup_key in ([uploaded_key] if uploaded_key else []) + preview_uploads:
            try:
                # A lost commit acknowledgement may already have persisted this asset.
                # Prefer an orphan over deleting an output referenced by the database.
                with SESSION_LOCAL() as session:
                    referenced = session.scalar(select(MediaAssetOrm.id).where(MediaAssetOrm.object_key == cleanup_key))
                if not referenced:
                    delete_media_object(cleanup_key)
            except Exception:
                logger.warning("Video temporary output cleanup deferred: %s", job_id)


@celery_app.task(name="postbridge.video.settle_scenes", soft_time_limit=120, time_limit=150)
def settle_video_scenes(job_id):
    from postbridge.services.video_autopilot import VideoAutopilot
    from postbridge.services.video_generation import settle_pending
    from postbridge.services.video_image_generation import settle_pending_images
    from postbridge.services.video_openai_media import settle_pending as settle_openai_media
    token = str(uuid4())
    with SESSION_LOCAL() as db:
        job = db.scalar(select(VideoProductionJobOrm).where(VideoProductionJobOrm.id == job_id).with_for_update())
        now = datetime.now(UTC)
        lease = job.lease_until if job else None
        if lease and lease.tzinfo is None:
            lease = lease.replace(tzinfo=UTC)
        if not job or job.status not in {"cancelled", "failed"} or lease and lease > now:
            return
        job.lease_token, job.lease_until = token, now + timedelta(seconds=180)
        db.commit()
    try:
        for settle in (settle_pending, settle_pending_images, settle_openai_media):
            try:
                settle(VideoAutopilot(SESSION_LOCAL, job_id, token))
            except Exception:
                logger.warning("Video scene settlement deferred: %s", job_id)
    finally:
        with SESSION_LOCAL() as db:
            db.execute(update(VideoProductionJobOrm).where(VideoProductionJobOrm.id == job_id,
                VideoProductionJobOrm.lease_token == token).values(lease_until=datetime.now(UTC) + timedelta(minutes=5)))
            db.commit()
