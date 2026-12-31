"""Celery tasks for background media generation."""

from __future__ import annotations

import logging
import json
from datetime import UTC, datetime, timedelta
import hashlib

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from postbridge.config import get_settings
from postbridge.db import SESSION_LOCAL
from postbridge.domain.errors import PostbridgeError, ValidationError
from postbridge.infrastructure.crypto.credentials import decrypt_credential_secret
from postbridge.models.domain import ContentItemOrm, InstallationSecretOrm, MediaGenerationJobOrm, TenantOrm
from postbridge.integrations.gitsell.image_generation import PENDING, UNKNOWN, is_gitsell_image_gateway, read_image
from postbridge.services.ai_image_generation import build_post_image_prompt, generate_image_bytes
from postbridge.services import editorial_image_billing, hosted_image_generation
from postbridge.services.media_assets import store_media_asset
from postbridge.services.postbridge_workspace_content import update_postbridge_content_item
from postbridge.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


def _tenant_ai_gateway_payload(session: Session, tenant_id: str) -> tuple[dict, dict]:
    row = session.scalar(
        select(InstallationSecretOrm).where(
            InstallationSecretOrm.tenant_id == tenant_id,
            InstallationSecretOrm.category == "ai_gateway",
        )
    )
    if row is None:
        return {}, {}
    config = {}
    if row.config_json:
        try:
            loaded = json.loads(row.config_json)
            if isinstance(loaded, dict):
                config = loaded
        except json.JSONDecodeError as exc:
            raise ValidationError(
                code="VALIDATION_INSTALLATION_SECRET_CONFIG_JSON",
                message="AI gateway installation config is not valid JSON",
                details={"category": "ai_gateway"},
            ) from exc
    secret = {}
    try:
        raw = decrypt_credential_secret(row.encrypted_secret)
    except PostbridgeError as exc:
        raise ValidationError(
            code="VALIDATION_INSTALLATION_SECRET_DECRYPT_FAILED",
            message="AI gateway installation secret could not be decrypted",
            details={"category": "ai_gateway", "reason": exc.code},
        ) from exc
    if raw:
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                secret = loaded
        except json.JSONDecodeError as exc:
            raise ValidationError(
                code="VALIDATION_INSTALLATION_SECRET_JSON",
                message="AI gateway installation secret is not valid JSON",
                details={"category": "ai_gateway"},
            ) from exc
    return config, secret


def _record_failure(job: MediaGenerationJobOrm, exc: Exception, *, reconcile: bool = False) -> None:
    job.status = "running" if reconcile else "failed"
    job.completed_at = None if reconcile else datetime.now(UTC)
    job.updated_at = datetime.now(UTC)
    if isinstance(exc, PostbridgeError):
        job.error_code = exc.code
        job.error_message = exc.message
        job.error_payload = {"details": exc.details, "source": exc.source, "retryable": exc.retryable}
        if (job.request_payload or {}).get(hosted_image_generation.DECISION_KEY):
            # Keep the first known operation id even after later transport failures.
            previous = (job.request_payload or {}).get("_platform_image_receipt") or {}
            if exc.details.get("gateway_operation_id") and not previous.get("gateway_operation_id"):
                job.request_payload = {**job.request_payload, "_platform_image_receipt": {
                    **previous, "gateway_operation_id": exc.details["gateway_operation_id"],
                }}
        usage = exc.details.get("billed_gt")
        if type(usage) is int and usage >= 0:
            job.usage_tokens_charged = usage
    else:
        job.error_code = "MEDIA_GENERATION_FAILED"
        job.error_message = "The generated image could not be saved"
        job.error_payload = {}

def _patch_content_item(session: Session, job: MediaGenerationJobOrm, url: str) -> None:
    if not job.content_item_id:
        return
    row = session.get(ContentItemOrm, job.content_item_id)
    if row is None or row.tenant_id != job.tenant_id:
        return
    if job.target == "cover":
        update_postbridge_content_item(session, row=row, cover_image_url=url)
    else:
        update_postbridge_content_item(session, row=row, media_url=url, media_urls=[url], cover_image_url=url)
    structured = {}
    if row.body_structured_json:
        try:
            loaded = json.loads(row.body_structured_json)
            if isinstance(loaded, dict):
                structured = loaded
        except json.JSONDecodeError:
            structured = {}
    structured["cover_image_url"] = url
    postbridge_extra = structured.get("postbridge") if isinstance(structured.get("postbridge"), dict) else {}
    postbridge_extra["cover_image_url"] = url
    structured["postbridge"] = postbridge_extra
    row.body_structured_json = json.dumps(structured, ensure_ascii=True)
    session.add(row)


_RECONCILE_AFTER = timedelta(minutes=2)
_RECONCILE_LIMIT = timedelta(hours=24)
_BILLING_AUTHORIZED = "_editorial_image_authorized"
_BILLING_RECORDED = "_editorial_image_billed"
_BILLING_ATTEMPTED_AT = "_editorial_image_billing_attempted_at"


def _gateway_options(session, tenant_id):
    config, secret = _tenant_ai_gateway_payload(session, tenant_id)
    return {
        "base_url": config.get("base_url") or secret.get("base_url"),
        "api_key": secret.get("api_key"),
        "image_size": config.get("image_size") or secret.get("image_size"),
        "model": config.get("image_model") or secret.get("image_model"),
    }


def _base_url(options):
    return (options.get("base_url") or get_settings().ai_gateway_base_url or "").strip().rstrip("/")


def _gateway_hash(base_url):
    return hashlib.sha256(base_url.encode()).hexdigest()


def _running_job(session, job_id, *, skip_locked=False):
    return session.scalar(select(MediaGenerationJobOrm).where(
        MediaGenerationJobOrm.id == job_id, MediaGenerationJobOrm.status == "running",
    ).with_for_update(skip_locked=skip_locked).execution_options(populate_existing=True))


def _finish(session, job, result):
    job.usage_tokens_charged = result.usage_tokens_charged
    if result.audit:
        job.request_payload = {**job.request_payload, "_platform_image_receipt": result.audit}
    stored = store_media_asset(session, tenant_id=job.tenant_id, data=result.data,
                              content_type=result.content_type, deduplicate=True, commit=False)
    _patch_content_item(session, job, stored["url"])
    job.status, job.url, job.media_asset_id = "completed", stored["url"], stored["media_asset_id"]
    job.error_code = job.error_message = job.error_payload = None
    job.completed_at = datetime.now(UTC)
    session.commit()


def _finish_or_hold(session, job_id, result, *, reconcile):
    try:
        job = _running_job(session, job_id)
        if job is not None:
            _finish(session, job, result)
    except Exception as exc:
        session.rollback()
        job = _running_job(session, job_id)
        if job is not None:
            job.usage_tokens_charged = result.usage_tokens_charged
            if result.audit:
                job.request_payload = {**job.request_payload, "_platform_image_receipt": result.audit}
            # A known charged result may be read again; generation is never reissued.
            _record_failure(job, exc, reconcile=reconcile and getattr(exc, "code", None) != "VALIDATION_FILE_TOO_LARGE")
            session.commit()
    job = session.get(MediaGenerationJobOrm, job_id)
    return {"status": job.status if job else "missing"}


def enqueue_media_generation_job(job_id: str, correlation_id: str | None = None) -> bool:
    try:
        process_media_generation_job_task.delay(job_id, correlation_id)
        return True
    except Exception:
        logger.warning("Media generation dispatch pending for job %s", job_id)
        return False


@celery_app.task(name="postbridge.media_generation.process_job")
def process_media_generation_job_task(job_id: str, correlation_id: str | None = None) -> dict[str, str]:
    with SESSION_LOCAL() as session:
        claimed = session.execute(update(MediaGenerationJobOrm).where(
            MediaGenerationJobOrm.id == job_id, MediaGenerationJobOrm.status == "pending",
        ).values(status="running", updated_at=datetime.now(UTC))).rowcount
        session.commit()
        job = session.get(MediaGenerationJobOrm, job_id)
        if not claimed or job is None:
            return {"status": job.status if job else "missing"}

        gitsell = False
        key = job.id
        try:
            payload = job.request_payload or {}
            if release_id := payload.get("ready_buffer_release_id"):
                from postbridge.services.ready_release_refill import require_current_preparation
                require_current_preparation(session, release_id, job.tenant_id, media_job_id=job_id)
            tenant = session.get(TenantOrm, job.tenant_id)
            if tenant is None:
                raise RuntimeError("The generation workspace no longer exists")
            job.prompt = build_post_image_prompt(
                user_prompt=payload.get("prompt"), title=payload.get("title"), summary=payload.get("summary"),
                content_md=payload.get("content_md"), style_prompt=payload.get("style_prompt") or tenant.image_style_prompt,
            )
            settings = get_settings()
            governed = settings.postbridge_app_mode == "saas" and payload.get(editorial_image_billing.PLATFORM_IMAGE_POLICY) == 1
            scheduled = settings.postbridge_app_mode == "saas" and editorial_image_billing.is_scheduled_editorial_job(session, job)
            if governed or scheduled:
                origin = editorial_image_billing.ORIGIN if scheduled else editorial_image_billing.INTERACTIVE_ORIGIN
                payload = {**payload, editorial_image_billing.ORIGIN_KEY: origin}
                job.request_payload = payload
                tenant_id, requester_id = job.tenant_id, job.requester_user_id
                session.commit()
                receipt = editorial_image_billing.authorize(tenant_id, job_id, requester_id)
                payload = {**payload, _BILLING_AUTHORIZED: True}
            prompt = job.prompt
            if governed:
                decision, body = hosted_image_generation.prepare(receipt, prompt)
                job.prompt = body["prompt"]
                quota_bypass = receipt.get("workspace_quota_bypass") is True
                if quota_bypass and (scheduled or not payload.get("_workspace_quota_bypass_requested")):
                    raise ValidationError(code="MEDIA_GENERATION_BUDGET_DENIED", message="Image budget authority did not match the request")
                base = _base_url({})
                gitsell = True
                job.request_payload = {**payload, "_gitsell_image": _gateway_hash(base),
                                       "_workspace_quota_bypass": quota_bypass, hosted_image_generation.DECISION_KEY: decision}
                job.updated_at = datetime.now(UTC)
                session.commit()
                result = hosted_image_generation.exchange(key, decision, base, body=body)
            else:
                options = _gateway_options(session, job.tenant_id)
                options["model"] = payload.get("model") or options["model"]
                base = _base_url(options)
                gitsell = is_gitsell_image_gateway(base)
                if gitsell:
                    payload = {**payload, "_gitsell_image": _gateway_hash(base)}
                    options["base_url"] = base
                job.request_payload = payload
                correlation = correlation_id or job.correlation_id
                # Preserve the original paid operation key and gateway before dispatch.
                session.commit()
                result = generate_image_bytes(prompt, **options, correlation_id=correlation,
                                              **({"request_key": key} if gitsell else {}))
        except Exception as exc:
            session.rollback()
            job = _running_job(session, job_id)
            if job is not None:
                _record_failure(job, exc, reconcile=gitsell and getattr(exc, "code", None) in {UNKNOWN, PENDING})
                session.commit()
            return {"status": job.status if job else "missing"}
        return _finish_or_hold(session, job_id, result, reconcile=gitsell)


@celery_app.task(name="postbridge.media_generation.reconcile")
def reconcile_media_generation_job_task(job_id: str) -> dict[str, str]:
    with SESSION_LOCAL() as session:
        job = _running_job(session, job_id, skip_locked=True)
        if job is None:
            return {"status": "skipped"}
        now = datetime.now(UTC)
        if _utc(job.updated_at) > now - _RECONCILE_AFTER:
            return {"status": "running"}
        gateway = (job.request_payload or {}).get("_gitsell_image")
        if not gateway:
            if _utc(job.updated_at) > now - _legacy_timeout():
                return {"status": "running"}
            _record_failure(job, ValidationError(code=UNKNOWN, message="The interrupted image request needs reconciliation"))
            session.commit()
            return {"status": "failed"}
        try:
            decision = (job.request_payload or {}).get(hosted_image_generation.DECISION_KEY)
            options = {} if decision else _gateway_options(session, job.tenant_id)
            base = _base_url(options)
            if not is_gitsell_image_gateway(base) or _gateway_hash(base) != gateway:
                raise ValidationError(code=UNKNOWN, message="The original image gateway is unavailable for reconciliation")
            if decision:
                prior_receipt = (job.request_payload or {}).get("_platform_image_receipt") or {}
                result = hosted_image_generation.exchange(job.id, decision, base, known_units=job.usage_tokens_charged,
                                                           operation_id=prior_receipt.get("gateway_operation_id"))
            else:
                result = read_image(base_url=base, api_key=options["api_key"] or get_settings().ai_gateway_api_key,
                                    request_key=job.id)
        except Exception as exc:
            _record_failure(job, exc, reconcile=getattr(exc, "code", None) in {UNKNOWN, PENDING}
                            and _utc(job.created_at) > now - _RECONCILE_LIMIT)
            session.commit()
            return {"status": job.status}
        return _finish_or_hold(session, job_id, result, reconcile=True)


def _utc(value):
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _legacy_timeout():
    return timedelta(seconds=max(900, get_settings().ai_image_generation_timeout_seconds + 60))


def _unsettled_image_billing():
    payload = MediaGenerationJobOrm.request_payload
    return (
        payload[_BILLING_AUTHORIZED].as_boolean().is_(True),
        payload[_BILLING_RECORDED].as_boolean().is_not(True),
        MediaGenerationJobOrm.status.in_(("completed", "failed")),
    )


@celery_app.task(name="postbridge.media_generation.settle_billing")
def settle_editorial_image_billing_task(job_id: str) -> bool:
    with SESSION_LOCAL() as session:
        query = select(MediaGenerationJobOrm).where(MediaGenerationJobOrm.id == job_id, *_unsettled_image_billing())
        job = session.scalar(query)
        if job is None:
            return False
        session.expunge(job)
    recorded = editorial_image_billing.settle(job)
    with SESSION_LOCAL() as session:
        row = session.scalar(query.with_for_update())
        if row is not None:
            row.request_payload = {
                **row.request_payload,
                _BILLING_RECORDED: recorded,
                _BILLING_ATTEMPTED_AT: datetime.now(UTC).isoformat(),
            }
            session.commit()
        return recorded


@celery_app.task(name="postbridge.media_generation.dispatch")
def dispatch_media_generation_jobs_task() -> int:
    now = datetime.now(UTC)
    with SESSION_LOCAL() as session:
        pending = session.execute(select(MediaGenerationJobOrm.id, MediaGenerationJobOrm.correlation_id).where(
            MediaGenerationJobOrm.status == "pending",
        ).order_by(MediaGenerationJobOrm.created_at, MediaGenerationJobOrm.id).limit(25)).all()
        binding = MediaGenerationJobOrm.request_payload["_gitsell_image"].as_string()
        running = session.scalars(select(MediaGenerationJobOrm.id).where(
            MediaGenerationJobOrm.status == "running",
            ((binding.is_not(None)) & (MediaGenerationJobOrm.updated_at <= now - _RECONCILE_AFTER))
            | ((binding.is_(None)) & (MediaGenerationJobOrm.updated_at <= now - _legacy_timeout())),
        ).order_by(MediaGenerationJobOrm.updated_at, MediaGenerationJobOrm.id).limit(25)).all()
        attempted_at = MediaGenerationJobOrm.request_payload[_BILLING_ATTEMPTED_AT].as_string()
        unsettled = session.scalars(select(MediaGenerationJobOrm.id).where(
            *_unsettled_image_billing(),
        ).order_by(attempted_at.asc().nulls_first(), MediaGenerationJobOrm.created_at, MediaGenerationJobOrm.id).limit(25)).all()
    dispatched = sum(enqueue_media_generation_job(job_id, correlation) for job_id, correlation in pending)
    for task, job_ids in ((reconcile_media_generation_job_task, running), (settle_editorial_image_billing_task, unsettled)):
        for job_id in job_ids:
            try:
                task.delay(job_id)
                dispatched += 1
            except Exception:
                logger.warning("%s dispatch pending for job %s", task.name, job_id)
    return dispatched
