"""Service-only settings and approval of fixed releases on authorized schedules."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from postbridge.api.service_auth import require_service_tenant
from postbridge.config import get_settings
from postbridge.db import get_db_session
from postbridge.domain.errors import PostbridgeError, ValidationError
from postbridge.services.ready_release_buffer import ReadyBufferSettings, SourceProbe, configure_by_owner, status
from postbridge.services.ready_release_handoff import approve_video_claim, read_video_claim

router = APIRouter()
PATH = "/internal/service/agent/tasks/{task_id}/ready-buffer"
CLAIM_PATH = PATH + "/claims/{release_id}"


class BufferUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    actor_user_id: str = Field(min_length=1, max_length=128)
    horizon: int | None = Field(default=None, ge=1, le=12)
    max_attempts: int | None = Field(default=None, ge=1, le=24)
    sources: list[SourceProbe] | None = Field(default=None, min_length=1, max_length=24)
    material_source_task_id: UUID | None = None
    generate_image: bool = False
    editorial_language: Literal["ru", "en"] = "en"


class FinalizeClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


def _failure(request, exc, *, claim=False):
    code = exc.code
    status_code = 404 if code == "READY_BUFFER_NOT_FOUND" else 409 if claim else 422
    if code == "READY_BUFFER_CONSENT_REQUIRED":
        status_code = 403
    return JSONResponse(status_code=status_code, content=exc.to_dict(correlation_id=request.state.correlation_id))


def _authenticated_service_tenant(request: Request):
    if not get_settings().core_service_token:
        raise ValidationError(code="AUTH_UNAUTHORIZED", message="Core service authentication is required")
    return require_service_tenant(request)


@router.get(PATH, include_in_schema=False)
def ready_buffer_status(task_id: UUID, request: Request, tenant_id: str = Depends(_authenticated_service_tenant),
                        session: Session = Depends(get_db_session)):
    try:
        return status(session, tenant_id, str(task_id))
    except PostbridgeError as exc:
        return _failure(request, exc)


@router.put(PATH, include_in_schema=False)
def update_ready_buffer(task_id: UUID, body: BufferUpdate, request: Request,
                        tenant_id: str = Depends(_authenticated_service_tenant), session: Session = Depends(get_db_session)):
    settings = None
    if body.enabled:
        if body.horizon is None or body.max_attempts is None or not body.sources:
            from postbridge.services.ready_release_buffer import _error
            return _failure(request, _error("SETTINGS_REQUIRED", "Choose a horizon and permitted source probes"))
        settings = ReadyBufferSettings.model_validate(body.model_dump(exclude={"enabled", "actor_user_id"}))
    try:
        result = configure_by_owner(session, tenant_id, str(task_id), body.actor_user_id, settings)
        session.commit()
        return result
    except PostbridgeError as exc:
        return _failure(request, exc)


@router.get(CLAIM_PATH, include_in_schema=False)
def get_ready_claim(task_id: UUID, release_id: UUID, request: Request,
                    tenant_id: str = Depends(_authenticated_service_tenant), session: Session = Depends(get_db_session)):
    try:
        return read_video_claim(session, tenant_id, str(task_id), str(release_id))
    except PostbridgeError as exc:
        return _failure(request, exc, claim=True)


@router.post(CLAIM_PATH, include_in_schema=False)
def finalize_ready_claim(task_id: UUID, release_id: UUID, body: FinalizeClaim, request: Request,
                         tenant_id: str = Depends(_authenticated_service_tenant), session: Session = Depends(get_db_session)):
    try:
        result = approve_video_claim(session, tenant_id, str(task_id), str(release_id), body.claim_hash)
        session.commit()
        return result
    except PostbridgeError as exc:
        return _failure(request, exc, claim=True)
