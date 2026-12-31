"""Shared video API for the hosted BFF and authenticated self-host app."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, Header, Query, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from postbridge.api.service_auth import require_service_tenant
from postbridge.config import get_settings
from postbridge.db import get_db_session
from postbridge.domain.errors import PostbridgeError
from postbridge.services import video_studio as service
from postbridge.services import video_scene_edits as scene_edits
from postbridge.services.video_media import MAX_UPLOAD_BYTES, video_error
from postbridge.services.video_post_drafts import PrepareVideoPost, prepare_post_draft
from postbridge.services.video_publication import ApproveVideoPublication, approve_publication, publication_view, retry_failed_target, cancel_pending
from postbridge.services.video_publication import reconcile_target
from postbridge.services.video_delivery_time import RescheduleVideoPublication, reschedule_publication
from postbridge.services.video_speech import VoiceVariantRequest, create_voice_variant
from postbridge.services.video_library import MaterialUpdate, list_materials, update_material, get_material
from postbridge.services import video_batches as batches
from postbridge.services import video_schedules as schedules
from postbridge.services import video_target_recovery as recovery


def selfhost_tenant(request: Request, session: Session = Depends(get_db_session)) -> str:
    from postbridge.api.app_public import _require_selfhost_tenant, require_selfhost_app_auth
    require_selfhost_app_auth(request, authorization=request.headers.get("Authorization"), session=session)
    return _require_selfhost_tenant(session).id


class CancelVideo(BaseModel):
    expected_version: int = Field(ge=1)
    source_version: int | None = Field(default=None, ge=1)


def build_router(prefix, tenant_dependency):
    router = APIRouter(prefix=prefix, tags=["video-studio"])

    def platform_mode(request: Request) -> dict | None:
        if tenant_dependency is not require_service_tenant or get_settings().postbridge_app_mode != "saas":
            return None
        if not get_settings().core_service_token:
            return {}
        mode = request.headers.get("X-Postbridge-Video-Generation-Mode", "")
        revision = request.headers.get("X-Postbridge-Video-Generation-Revision", "")
        if mode not in {"openai", "gemini"} or not revision.isascii() or not revision.isdecimal() or len(revision) > 19:
            return {}
        return {"mode": mode, "revision": int(revision)}

    def batch_policy(request: Request) -> dict:
        policy = {}
        if (tenant_dependency is require_service_tenant and get_settings().core_service_token
                and request.headers.get("X-Video-Workspace-Quota-Bypass") == "true"):
            policy["workspace_quota_bypass"] = True
        if (mode := platform_mode(request)) is not None:
            policy["platform_media_mode"] = mode
        return policy

    @router.get("/capabilities")
    def capabilities(request: Request, tenant_id: str = Depends(tenant_dependency)):
        hosted = get_settings().postbridge_app_mode == "saas"
        result = service.capabilities(check_gateway=not hosted)
        if hosted:
            scope = platform_mode(request) or {}
            provider = {"openai": "openai", "gemini": "google"}.get(scope.get("mode"))
            profiles = {
                stage: [entry for entry in choices if entry["provider"] == provider]
                for stage, choices in result["generation_profiles"].items()
            }
            speech = profiles["speech"]
            result.update(
                generation_profiles=profiles,
                generated_media=bool(profiles["image"]),
                speech_enabled=bool(speech),
                speech_languages=[language for language in result["speech_languages"]
                                  if any(entry["voices_by_language"].get(language) for entry in speech)],
                speech_voices=([voice for voice in result["speech_voices"]
                                if any(voice in voices for entry in speech for voices in entry["voices_by_language"].values())]
                               if provider == "google" else []),
            )
        return result

    @router.get("/generation-price")
    def generation_price(tenant_id: str = Depends(tenant_dependency)):
        from postbridge.services.video_generation import generation_price
        return generation_price()

    @router.get("/schedules")
    def video_schedules(tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        from sqlalchemy import select
        from postbridge.models.domain import AgentTaskOrm
        rows = session.scalars(select(AgentTaskOrm).where(AgentTaskOrm.tenant_id == tenant_id,
            AgentTaskOrm.mode == "video_autopilot").order_by(AgentTaskOrm.created_at.desc()).limit(200))
        return {"items": [schedules.schedule_payload(row) for row in rows]}

    @router.patch("/schedules/{task_id}")
    def edit_video_schedule(task_id: UUID, payload: schedules.VideoScheduleEdit,
                            tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        row = schedules.update_video_agent_task(session, tenant_id=tenant_id, task_id=str(task_id), **payload.model_dump())
        session.commit()
        return schedules.schedule_payload(row)

    @router.get("/tiktok/channels/{channel_id}/creator-info")
    def tiktok_creator_info(channel_id: UUID, tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        from postbridge.services.tiktok import get_creator_info
        return get_creator_info(session, tenant_id, str(channel_id))

    @router.delete("/tiktok/channels/{channel_id}/connection")
    def disconnect_tiktok(channel_id: UUID, tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        from postbridge.services.tiktok import disconnect
        return disconnect(session, tenant_id, str(channel_id))

    @router.get("")
    def list_projects(limit: int = Query(20, ge=1, le=50), offset: int = Query(0, ge=0),
                      tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        return service.list_projects(session, tenant_id, limit, offset)

    @router.post("", status_code=201)
    def create(payload: service.VideoCreate, request: Request, tenant_id: str = Depends(tenant_dependency),
               session: Session = Depends(get_db_session)):
        return service.create_project(session, tenant_id, payload, platform_mode=platform_mode(request))

    from postbridge.services import video_auto_publication as automatic

    @router.get("/schedule-bridges")
    def schedule_bridges(channel_id: UUID, tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        return automatic.schedule_bridges(session, tenant_id, str(channel_id))

    @router.post("/schedules/runs/{run_id}/auto-posts")
    def auto_posts(run_id: UUID, tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        return automatic.prepare_auto_posts(session, tenant_id, str(run_id))

    @router.get("/schedules/runs/{run_id}/posts/{content_id}/approval")
    def auto_approval(run_id: UUID, content_id: UUID, tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        return automatic.auto_approval(session, tenant_id, str(run_id), str(content_id)).model_dump(mode="json")

    @router.post("/schedules/runs/{run_id}/posts/{content_id}/approve")
    def auto_approve(run_id: UUID, content_id: UUID, payload: ApproveVideoPublication,
                     tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        return automatic.approve_auto_post(session, tenant_id, str(run_id), str(content_id), payload)

    @router.get("/materials")
    def materials(folder: str | None = Query(None, max_length=120), search: str = Query("", max_length=180),
                  limit: int = Query(20, ge=1, le=50), offset: int = Query(0, ge=0),
                  tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        return list_materials(session, tenant_id, folder=folder, search=search, limit=limit, offset=offset)

    @router.get("/materials/{asset_id}")
    def material(asset_id: UUID, tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        return get_material(session, tenant_id, str(asset_id))

    @router.patch("/materials/{asset_id}")
    def material_update(asset_id: UUID, payload: MaterialUpdate, tenant_id: str = Depends(tenant_dependency),
                        session: Session = Depends(get_db_session)):
        return update_material(session, tenant_id, str(asset_id), payload)

    @router.post("/media/upload", status_code=201)
    async def upload(file: UploadFile = File(...), tenant_id: str = Depends(tenant_dependency),
                     session: Session = Depends(get_db_session)):
        service.require_enabled()
        with TemporaryDirectory(prefix="postbridge-upload-") as tmp:
            path, size = Path(tmp) / "material", 0
            with path.open("wb") as destination:
                while chunk := await file.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        raise video_error("VIDEO_FILE_TOO_LARGE", "The maximum file size is 64 MB")
                    destination.write(chunk)
            # UploadFile is spooled by Starlette; probing and storage never block the event loop.
            return await asyncio.to_thread(service.store_video_material, session, tenant_id, path, name=file.filename)

    @router.get("/by-request/{request_key}")
    def by_request(request_key: str, tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        return service.project_by_request(session, tenant_id, request_key)

    @router.get("/batches")
    def list_batches(project_id: UUID | None = None, limit: int = Query(20, ge=1, le=50),
                     tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        return batches.list_batches(session, tenant_id, project_id=str(project_id) if project_id else None, limit=limit)

    from postbridge.services.video_metrics import VideoMetricsRequest, read_video_metrics

    @router.post("/publication-metrics")
    def publication_metrics(payload: VideoMetricsRequest, tenant_id: str = Depends(tenant_dependency),
                            session: Session = Depends(get_db_session)):
        return read_video_metrics(session, tenant_id, payload)

    @router.post("/batches", status_code=201)
    def create_batch(payload: batches.ProjectBatchCreate, request: Request, tenant_id: str = Depends(tenant_dependency),
                     session: Session = Depends(get_db_session)):
        return batches.create_project_batch(session, tenant_id, payload, policy=batch_policy(request))

    @router.get("/batches/{batch_id}")
    def get_batch(batch_id: UUID, tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        return batches.get_batch(session, tenant_id, str(batch_id))

    @router.post("/batches/{batch_id}/cancel")
    def cancel_batch(batch_id: UUID, tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        return batches.cancel_batch(session, tenant_id, str(batch_id))

    @router.post("/{project_id}/voice-batches", status_code=201)
    def create_voice_batch(project_id: UUID, payload: batches.VoiceBatchCreate, request: Request,
                           tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        return batches.create_voice_batch(session, tenant_id, str(project_id), payload, policy=batch_policy(request))

    if tenant_dependency is require_service_tenant:
        def recovery_response(request, operation):
            headers = {"Cache-Control": "no-store"}
            try:
                if not get_settings().core_service_token:
                    raise video_error("AUTH_UNAUTHORIZED", "Core service authentication is required")
                tenant_id = require_service_tenant(request)
                if str(UUID(tenant_id)) != tenant_id:
                    raise ValueError
            except ValueError:
                return JSONResponse({"code": "VIDEO_POST_NOT_FOUND"}, status_code=404, headers=headers)
            except PostbridgeError as exc:
                status = 401 if exc.code == "AUTH_UNAUTHORIZED" else 404
                return JSONResponse(exc.to_dict(correlation_id=request.state.correlation_id), status_code=status,
                                    headers=headers)
            try:
                return JSONResponse(operation(tenant_id), headers=headers)
            except PostbridgeError as exc:
                return JSONResponse(exc.to_dict(correlation_id=request.state.correlation_id),
                                    status_code=404 if exc.code.endswith("_NOT_FOUND") else 409, headers=headers)

        @router.post("/posts/{content_id}/publication/recovery/preview", include_in_schema=False)
        def preview_target_recovery(content_id: UUID, payload: recovery.RecoveryPreview, request: Request,
                                    session: Session = Depends(get_db_session)):
            return recovery_response(request, lambda tenant: recovery.preview_recovery(session, tenant, str(content_id), payload))

        @router.get("/posts/{content_id}/publication/recovery", include_in_schema=False)
        def read_target_recovery(content_id: UUID, request: Request, actor_user_id: recovery.Scope,
                                 key: Annotated[recovery.Key, Header(alias="Idempotency-Key")],
                                 session: Session = Depends(get_db_session)):
            return recovery_response(request, lambda tenant: recovery.read_recovery(session, tenant, str(content_id), actor_user_id, key))

        @router.post("/posts/{content_id}/publication/recovery", include_in_schema=False)
        def restore_video_target(content_id: UUID, payload: recovery.RecoverTarget, request: Request,
                                 key: Annotated[recovery.Key, Header(alias="Idempotency-Key")],
                                 session: Session = Depends(get_db_session)):
            def restore(tenant):
                result = recovery.restore_target(session, tenant, str(content_id), payload, key)
                session.commit()
                return result

            return recovery_response(request, restore)

        @router.get("/posts/{content_id}/publication-provenance", include_in_schema=False)
        def provenance(content_id: UUID, request: Request, session: Session = Depends(get_db_session)):
            from postbridge.services.video_publication import publication_provenance

            headers = {"Cache-Control": "no-store"}
            try:
                if not get_settings().core_service_token:
                    raise video_error("AUTH_UNAUTHORIZED", "Core service authentication is required")
                tenant_id = require_service_tenant(request)
                if str(UUID(tenant_id)) != tenant_id:
                    raise ValueError
                return JSONResponse(publication_provenance(session, tenant_id, str(content_id)), headers=headers)
            except ValueError:
                return JSONResponse({"code": "VIDEO_POST_NOT_FOUND"}, status_code=404, headers=headers)
            except PostbridgeError as exc:
                status = {"VIDEO_POST_NOT_FOUND": 404, "AUTH_UNAUTHORIZED": 401}.get(exc.code, 409)
                return JSONResponse(exc.to_dict(correlation_id=request.state.correlation_id), status_code=status,
                                    headers=headers)

    @router.get("/posts/{content_id}/publication")
    def publication(content_id: UUID, tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        return publication_view(session, tenant_id, str(content_id))

    @router.post("/posts/{content_id}/publication/approve")
    def approve(content_id: UUID, payload: ApproveVideoPublication, tenant_id: str = Depends(tenant_dependency),
                session: Session = Depends(get_db_session)):
        return approve_publication(session, tenant_id, str(content_id), payload)

    @router.post("/posts/{content_id}/publication/targets/{target_id}/retry")
    def retry(content_id: UUID, target_id: UUID, tenant_id: str = Depends(tenant_dependency),
              session: Session = Depends(get_db_session)):
        return retry_failed_target(session, tenant_id, str(content_id), str(target_id))

    @router.post("/posts/{content_id}/publication/cancel")
    def cancel_delivery(content_id: UUID, tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        return cancel_pending(session, tenant_id, str(content_id))

    @router.post("/posts/{content_id}/publication/targets/{target_id}/reconcile")
    def reconcile_delivery(content_id: UUID, target_id: UUID, tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        return reconcile_target(session, tenant_id, str(content_id), str(target_id))

    @router.post("/posts/{content_id}/publication/reschedule")
    def reschedule_delivery(content_id: UUID, payload: RescheduleVideoPublication, tenant_id: str = Depends(tenant_dependency),
                            session: Session = Depends(get_db_session)):
        return reschedule_publication(session, tenant_id, str(content_id), payload)

    @router.get("/{project_id}")
    def get(project_id: UUID, tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        return service.get_project(session, tenant_id, str(project_id))

    @router.post("/{project_id}/revisions", status_code=201)
    def revise(project_id: UUID, payload: service.VideoRevise, request: Request, tenant_id: str = Depends(tenant_dependency),
               session: Session = Depends(get_db_session)):
        return service.revise_project(session, tenant_id, str(project_id), payload, platform_mode=platform_mode(request))

    @router.post("/{project_id}/scene-edits/preview")
    def preview_scene_edit(project_id: UUID, payload: scene_edits.SceneEdits,
                           tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        return scene_edits.preview_scene_edits(session, tenant_id, str(project_id), payload)

    @router.post("/{project_id}/scene-edits", status_code=201)
    def apply_scene_edit(project_id: UUID, payload: scene_edits.ApplySceneEdits, request: Request,
                         tenant_id: str = Depends(tenant_dependency), session: Session = Depends(get_db_session)):
        return scene_edits.apply_scene_edits(session, tenant_id, str(project_id), payload, platform_mode=platform_mode(request))

    @router.post("/{project_id}/cancel")
    def cancel(project_id: UUID, payload: CancelVideo, tenant_id: str = Depends(tenant_dependency),
               session: Session = Depends(get_db_session)):
        return service.cancel_project(session, tenant_id, str(project_id), payload.expected_version, payload.source_version)

    @router.post("/{project_id}/voice-variants", status_code=201)
    def voice_variant(project_id: UUID, payload: VoiceVariantRequest, request: Request, tenant_id: str = Depends(tenant_dependency),
                      session: Session = Depends(get_db_session)):
        return create_voice_variant(session, tenant_id, str(project_id), payload, platform_mode=platform_mode(request))

    @router.post("/{project_id}/post-draft")
    def prepare_post(project_id: UUID, payload: PrepareVideoPost, tenant_id: str = Depends(tenant_dependency),
                     session: Session = Depends(get_db_session)):
        return prepare_post_draft(session, tenant_id, str(project_id), payload)

    return router


router = build_router("/internal/service/videos", require_service_tenant)
selfhost_router = build_router("/api/app/videos", selfhost_tenant)
