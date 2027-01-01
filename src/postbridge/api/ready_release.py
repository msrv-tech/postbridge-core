"""Service-only settings and approval of fixed releases on authorized schedules."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy.orm import Session

from postbridge.api.service_auth import require_service_tenant
from postbridge.config import get_settings
from postbridge.db import get_db_session
from postbridge.domain.errors import PostbridgeError, ValidationError
from postbridge.services.ready_release_buffer import PreparedEditorialSettings, PreparedVideoSettings, ReadyBufferSettings, SourceProbe, configure_by_owner, status
from postbridge.services.ready_release_handoff import approve_video_claim, read_video_claim
from postbridge.services.prepared_video_stock import StockReview, read_review, resolve_review
from postbridge.services import (
    managed_editorial_output, managed_output_policy, managed_photo_ingress, managed_recurring_input, ready_release_buffer,
)
from postbridge.services.managed_policy_contract import ApprovalChange, ContextRead, Materialization, OwnerReceiptRead, ScopeBinding
from postbridge.services.managed_output_topic_index import ManagedTopicIndexRequest

router = APIRouter()
PATH = "/internal/service/agent/tasks/{task_id}/ready-buffer"
CLAIM_PATH = PATH + "/claims/{release_id}"
REVIEW_PATH = PATH + "/preparations/{run_id}/review"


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
    policy_consent: ApprovalChange | None = None


class PreparedBufferUpdate(PreparedVideoSettings):
    enabled: StrictBool
    actor_user_id: str = Field(min_length=1, max_length=128)


class PreparedEditorialBufferUpdate(PreparedEditorialSettings):
    enabled: StrictBool
    actor_user_id: str = Field(min_length=1, max_length=128)
    authority_bindings: list[ScopeBinding] | None = Field(default=None, min_length=1, max_length=8)


class FinalizeClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


def _failure(request, exc, *, claim=False):
    code = exc.code
    status_code = 404 if code == "READY_BUFFER_NOT_FOUND" else 409 if claim else 422
    if code in {"READY_BUFFER_TRANSITION_CHANGED", "READY_BUFFER_TRANSITION_NOT_DRAINED", "READY_BUFFER_POLICY_CHANGED"}:
        status_code = 409
    if code in {"READY_BUFFER_CONSENT_REQUIRED", "MATERIAL_ACTOR_REVOKED"}:
        status_code = 403
    if code == "MATERIAL_AUTH_SERVICE_UNAVAILABLE":
        status_code = 503
    return JSONResponse(status_code=status_code, content=exc.to_dict(correlation_id=request.state.correlation_id),
                        headers={"Cache-Control": "no-store"})


def _authenticated_service_tenant(request: Request):
    if not get_settings().core_service_token:
        raise ValidationError(code="AUTH_UNAUTHORIZED", message="Core service authentication is required")
    return require_service_tenant(request)


@router.get(PATH, include_in_schema=False)
def ready_buffer_status(task_id: UUID, request: Request, tenant_id: str = Depends(_authenticated_service_tenant),
                        session: Session = Depends(get_db_session)):
    try:
        return JSONResponse(jsonable_encoder(status(session, tenant_id, str(task_id))),
                            headers={"Cache-Control": "no-store"})
    except PostbridgeError as exc:
        return _failure(request, exc)


@router.get(PATH + "/producer-context", include_in_schema=False)
def read_ready_producer_context(task_id: UUID, request: Request,
                                tenant_id: str = Depends(_authenticated_service_tenant),
                                session: Session = Depends(get_db_session)):
    try:
        result = managed_editorial_output.producer_context(session, tenant_id, str(task_id))
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except PostbridgeError as exc:
        return _failure(request, exc, claim=True)


@router.post(PATH + "/producer-context", include_in_schema=False)
def read_ready_policy_context(task_id: UUID, body: ContextRead, request: Request,
                              tenant_id: str = Depends(_authenticated_service_tenant),
                              session: Session = Depends(get_db_session)):
    try:
        result = managed_output_policy.read_context(session, tenant_id, str(task_id), body)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except PostbridgeError as exc:
        return _failure(request, exc, claim=True)


@router.post(PATH + "/producer-inputs/{claim_id}/context", include_in_schema=False)
def read_ready_recurring_context(task_id: UUID, claim_id: UUID, body: managed_recurring_input.ContextRequest, request: Request,
                                 tenant_id: str = Depends(_authenticated_service_tenant),
                                 session: Session = Depends(get_db_session)):
    try:
        result = managed_recurring_input.read_context(session, tenant_id, str(task_id), claim_id, body)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except PostbridgeError as exc:
        return _failure(request, exc, claim=True)


PHOTO_INGRESS_PATH = PATH + "/producer-inputs/{claim_id}/photo-ingress"


@router.post(PHOTO_INGRESS_PATH + "/read", include_in_schema=False)
def read_ready_photo_ingress(task_id: UUID, claim_id: UUID, body: managed_photo_ingress.EntryRequest, request: Request,
                             tenant_id: str = Depends(_authenticated_service_tenant),
                             session: Session = Depends(get_db_session)):
    try:
        result = managed_photo_ingress.read_entry(session, tenant_id, str(task_id), claim_id, body)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except PostbridgeError as exc:
        return _failure(request, exc, claim=True)


@router.post(PHOTO_INGRESS_PATH + "/jpeg", include_in_schema=False)
def read_ready_photo_jpeg(task_id: UUID, claim_id: UUID, body: managed_photo_ingress.EntryRequest, request: Request,
                          tenant_id: str = Depends(_authenticated_service_tenant),
                          session: Session = Depends(get_db_session)):
    try:
        data, checksum = managed_photo_ingress.read_entry(session, tenant_id, str(task_id), claim_id, body, jpeg=True)
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store", "X-Material-SHA256": checksum})
    except PostbridgeError as exc:
        return _failure(request, exc, claim=True)


@router.post(PATH + "/topic-index", include_in_schema=False)
def managed_output_topic_index(
    task_id: UUID,
    request: Request,
    body: ManagedTopicIndexRequest,
    tenant_id: str = Depends(_authenticated_service_tenant),
    session: Session = Depends(get_db_session),
):
    from postbridge.services.managed_output_topic_index import execute

    try:
        result = execute(session, tenant_id, str(task_id), body)
        session.commit()
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except PostbridgeError as exc:
        session.rollback()
        return _failure(request, exc, claim=True)


@router.put(PATH, include_in_schema=False)
def update_ready_buffer(task_id: UUID, body: PreparedEditorialBufferUpdate | PreparedBufferUpdate | BufferUpdate, request: Request,
                        tenant_id: str = Depends(_authenticated_service_tenant), session: Session = Depends(get_db_session)):
    from postbridge.services.ready_release_buffer import _error

    settings = None
    try:
        command = getattr(body, "policy_consent", None)
        authority = None
        if isinstance(body, PreparedEditorialBufferUpdate):
            authority = body.authority_bindings
            producer = body.managed_output.producer if body.managed_output else None
            command = getattr(producer, "policy_consent", None)
        if command:
            if command.action == "approve" and (not isinstance(body, PreparedEditorialBufferUpdate) or not body.enabled):
                raise _error("CONSENT_REQUIRED", "Preview and approve the proposed settings")
            settings = (PreparedEditorialSettings.model_validate(body.model_dump(by_alias=True, exclude={
                "actor_user_id", "enabled", "authority_bindings"})) if isinstance(body, PreparedEditorialBufferUpdate) else None)
            inputs = body.model_dump(mode="json", by_alias=True, exclude={"actor_user_id", "authority_bindings"}, exclude_none=True)
            result = managed_output_policy.owner_update(session, tenant_id, str(task_id), body.actor_user_id,
                inputs, settings, authority, command)
            session.commit()
            return JSONResponse(jsonable_encoder(result), headers={"Cache-Control": "no-store"})
        if authority is not None:
            raise _error("CONSENT_REQUIRED", "Use the authenticated policy preview and approval")
        if isinstance(body, (PreparedBufferUpdate, PreparedEditorialBufferUpdate)):
            if not body.enabled:
                raise _error("SETTINGS_REQUIRED", "Use the regular disabled form to turn off a buffer")
            settings_model = PreparedEditorialSettings if isinstance(body, PreparedEditorialBufferUpdate) else PreparedVideoSettings
            settings = settings_model.model_validate(body.model_dump(by_alias=True, exclude={"enabled", "actor_user_id", "authority_bindings"}))
        elif body.enabled:
            if body.horizon is None or body.max_attempts is None or not body.sources:
                raise _error("SETTINGS_REQUIRED", "Choose a horizon and permitted source probes")
            settings = ReadyBufferSettings.model_validate(body.model_dump(
                by_alias=True, exclude={"enabled", "actor_user_id", "policy_consent"}))
        result = configure_by_owner(session, tenant_id, str(task_id), body.actor_user_id, settings)
        session.commit()
        return JSONResponse(jsonable_encoder(result), headers={"Cache-Control": "no-store"})
    except PostbridgeError as exc:
        return _failure(request, exc)


@router.post(PATH + "/policy-preview", include_in_schema=False)
def preview_ready_policy(task_id: UUID, body: PreparedEditorialBufferUpdate, request: Request,
                         tenant_id: str = Depends(_authenticated_service_tenant), session: Session = Depends(get_db_session)):
    try:
        producer = body.managed_output.producer if body.managed_output else None
        if not body.enabled or body.authority_bindings is None or getattr(producer, "policy_consent", None):
            raise ready_release_buffer._error("CONSENT_REQUIRED", "Preview the proposed configuration without consent")
        settings = PreparedEditorialSettings.model_validate(body.model_dump(
            by_alias=True, exclude={"actor_user_id", "enabled", "authority_bindings"}))
        result = managed_output_policy.preview(session, tenant_id, str(task_id), body.actor_user_id,
            settings, body.authority_bindings)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except PostbridgeError as exc:
        return _failure(request, exc)


@router.post(PATH + "/policy-receipts/read", include_in_schema=False)
def read_ready_policy_receipt(task_id: UUID, body: OwnerReceiptRead, request: Request,
                              tenant_id: str = Depends(_authenticated_service_tenant),
                              session: Session = Depends(get_db_session)):
    try:
        result = managed_output_policy.read_owner_receipt(session, tenant_id, str(task_id), body)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except PostbridgeError as exc:
        return _failure(request, exc)


@router.post(PATH + "/producer-materialization", include_in_schema=False)
def materialize_ready_producer(task_id: UUID, body: Materialization, request: Request,
                               tenant_id: str = Depends(_authenticated_service_tenant), session: Session = Depends(get_db_session)):
    try:
        result = managed_output_policy.materialize(session, tenant_id, str(task_id), body)
        session.commit()
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except PostbridgeError as exc:
        session.rollback()
        return _failure(request, exc, claim=True)


@router.get(PATH + "/producer-materialization/{claim_id}", include_in_schema=False)
def read_ready_producer_materialization(task_id: UUID, claim_id: UUID, request: Request,
                         tenant_id: str = Depends(_authenticated_service_tenant), session: Session = Depends(get_db_session)):
    try:
        result = managed_output_policy.read_materialization(session, tenant_id, str(task_id), str(claim_id))
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except PostbridgeError as exc:
        return _failure(request, exc, claim=True)


@router.get(REVIEW_PATH, include_in_schema=False)
def read_ready_review(task_id: UUID, run_id: UUID, request: Request,
                      tenant_id: str = Depends(_authenticated_service_tenant),
                      session: Session = Depends(get_db_session)):
    try:
        read = (managed_editorial_output.read_review if managed_editorial_output.is_preparation(
            session, str(task_id), str(run_id)) else read_review)
        result = read(session, tenant_id, str(task_id), str(run_id))
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except PostbridgeError as exc:
        return _failure(request, exc, claim=True)


@router.put(REVIEW_PATH, include_in_schema=False)
def update_ready_review(task_id: UUID, run_id: UUID, body: StockReview, request: Request,
                        tenant_id: str = Depends(_authenticated_service_tenant),
                        session: Session = Depends(get_db_session)):
    try:
        resolve = (managed_editorial_output.resolve_review if managed_editorial_output.is_preparation(
            session, str(task_id), str(run_id)) else resolve_review)
        result = resolve(session, tenant_id, str(task_id), str(run_id), body)
        session.commit()
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except PostbridgeError as exc:
        return _failure(request, exc, claim=True)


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
