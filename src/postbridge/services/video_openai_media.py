"""Persist one OpenAI media dispatch and reconcile it under the original GitSell key."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256

from sqlalchemy import select

from postbridge.config import get_settings
from postbridge.domain.errors import ExternalApiError
from postbridge.integrations.gitsell import openai_media as gateway
from postbridge.models.domain import VideoProductionJobOrm
from postbridge.services.video_media import video_error


KIND = "gitsell_openai_media_v1"
SETTLEMENT_PENDING = "openai_media_settlement_pending"
_ACTIVE_READBACK = timedelta(minutes=10)
_UNRESOLVED = {"started", "unknown"}
_TERMINAL = {"terminal_rejected", "expired", "invalid_result"}


class WaitingForOpenAIMedia(Exception):
    def __init__(self, stage):
        self.stage = stage


def _base(settings):
    return (settings.ai_gateway_base_url or "").rstrip("/")


def _binding(settings):
    # The v1 response does not expose a durable payer identifier. A replacement
    # credential cannot be assumed to belong to the payer of an open operation.
    return sha256(f"{_base(settings)}\x00{settings.ai_gateway_api_key or ''}".encode()).hexdigest()


def _pending(step):
    return step.get("kind") == KIND and (step["state"] in _UNRESOLVED
        or (step["state"] in _TERMINAL and "units" not in step))


def _save(engine, *, financial=True):
    engine.progress[SETTLEMENT_PENDING] = any(_pending(step) for step in engine.progress.get("steps", {}).values())
    engine.save(financial=financial)


def _record(engine, step, receipt, *, keep_result):
    previous = step.get("receipt") or {}
    finance = previous.get("finance", {})
    units = receipt.finance.get("billed_gt")
    if ((receipt.operation_id and previous.get("gateway_operation_id", receipt.operation_id) != receipt.operation_id)
            or (units is not None and step.get("units", units) != units)
            or any(value is not None and previous.get(name, value) != value for name, value in receipt.provider_refs.items())
            or (finance.get("provider_billed_usd") is not None and receipt.finance.get("provider_billed_usd") is not None
                and finance["provider_billed_usd"] != receipt.finance["provider_billed_usd"])):
        step.update(state="unknown", gateway_status="receipt_mismatch")
        _save(engine)
        return
    if units is not None:
        step["units"] = units
    step["receipt"] = {
        **previous,
        **({"gateway_operation_id": receipt.operation_id} if receipt.operation_id else {}),
        **{name: value for name, value in receipt.provider_refs.items() if value is not None},
        "finance": {**finance, **{name: value for name, value in receipt.finance.items()
                                  if value is not None or name not in finance}},
        **({"upstream_called": receipt.upstream_called} if receipt.upstream_called is not None else {}),
    }
    step["gateway_status"] = receipt.status
    step["provider_code"] = receipt.error_code
    if units is not None and units > step["max_units"]:
        step["state"] = "budget_violation"
    elif receipt.status in {"in_progress", "unknown"}:
        step["state"] = "unknown"
    elif receipt.status == "succeeded":
        step["state"] = "received" if keep_result else "settled"
        step["artifact"] = receipt.artifact
        if keep_result:
            step["response"] = receipt.result
    else:
        step["state"] = receipt.status
    # Keep accounting even if the asset is missing or its bytes cannot be consumed.
    _save(engine)


def _exchange(engine, step, settings, *, body=None, keep_result=True):
    if not settings.ai_gateway_api_key or _binding(settings) != step["gateway_binding"]:
        step.update(state="unknown", gateway_status="gateway_binding_changed")
        _save(engine)
        return
    try:
        receipt = gateway.read_operation(step["stage"], base=_base(settings), token=settings.ai_gateway_api_key,
            key=step["correlation_id"], expected=step["identity"], body=body,
            timeout=min(180, settings.ai_image_generation_timeout_seconds) if body is not None else 10)
    except ExternalApiError:
        step.update(state="unknown", gateway_status="unconfirmed")
        _save(engine)
    else:
        _record(engine, step, receipt, keep_result=keep_result)


def require_hosted_scope(db, tenant_id, revision_id, settings):
    if settings.postbridge_app_mode == "saas":
        from postbridge.services.video_provenance import schedule_execution

        job = db.scalar(select(VideoProductionJobOrm).where(
            VideoProductionJobOrm.tenant_id == tenant_id, VideoProductionJobOrm.revision_id == revision_id,
        ))
        if job and ((job.progress_json or {}).get("platform_media_generation") or {}).get("mode") == "openai":
            return
        execution = schedule_execution(db, tenant_id, revision_id)
        if (not execution or not execution.input_snapshot.get("media_generation_mode_required")
                or (execution.input_snapshot.get("media_generation") or {}).get("mode") != "openai"):
            raise video_error("VIDEO_GENERATION_PROFILE_UNAVAILABLE", "OpenAI media requires a committed Hosted platform decision")


def paid_media_step(engine, *, name, stage, payload, artifact_id, consume, restore):
    settings = get_settings()
    steps = engine.progress.setdefault("steps", {})
    step = steps.get(name)
    if step is not None:
        if (step.get("kind") != KIND or step["stage"] != stage or step["artifact_id"] != artifact_id
                or step["identity"]["request_body_sha256"] != gateway.body_digest({**payload, "max_units": step["max_units"]})):
            raise video_error("VIDEO_AI_RECONCILIATION_REQUIRED", "The original media operation must be reconciled")
        if step["state"] == "done":
            return step["result"]
        if _pending(step):
            _exchange(engine, step, settings)
    else:
        with engine.factory() as db:
            job = db.get(VideoProductionJobOrm, engine.job_id)
            require_hosted_scope(db, engine.tenant_id, job.revision_id, settings)
        if gateway.available_profiles(settings).get(stage) != payload["model"]:
            raise video_error("VIDEO_GENERATION_PROFILE_UNAVAILABLE", "The selected OpenAI media profile is unavailable")
        engine.authorize()
        units = engine.progress["billing"]["limit_units"] - engine.spent()
        request = {**payload, "max_units": units}
        gateway.validate_request(stage, request)
        identity = {"requested_model": request["model"], "request_body_sha256": gateway.body_digest(request)}
        if stage == "speech":
            identity.update(language=request["language"], voice=request["voice"], max_output_audio_ms=request["max_output_audio_ms"],
                            transcript_sha256=gateway.transcript_digest(request["text"]))
        step = {"kind": KIND, "stage": stage, "state": "started", "identity": identity,
                "model": request["model"], "max_units": units, "artifact_id": artifact_id,
                "correlation_id": f"video:{engine.job_id}:{name}", "gateway_binding": _binding(settings),
                "submitted_at": datetime.now(UTC).isoformat()}
        steps[name] = step
        _save(engine, financial=False)
        _exchange(engine, step, settings, body=request)
    if step["state"] == "received":
        result = restore() or consume(step["response"])
        step.update(state="done", result=result)
        step.pop("response", None)
        _save(engine)
        return result
    if step["state"] in _UNRESOLVED and datetime.now(UTC) - datetime.fromisoformat(step["submitted_at"]) < _ACTIVE_READBACK:
        raise WaitingForOpenAIMedia(stage)
    error = {"expired": "VIDEO_OPENAI_MEDIA_ARTIFACT_EXPIRED", "invalid_result": "VIDEO_OPENAI_MEDIA_INVALID_ARTIFACT",
             "terminal_rejected": "VIDEO_OPENAI_MEDIA_REJECTED", "budget_violation": "VIDEO_BUDGET_LIMIT_VIOLATION"}.get(
                 step["state"], "VIDEO_AI_RECONCILIATION_REQUIRED")
    if step.get("provider_code") in {"AI_REQUEST_BUDGET_EXCEEDED", "MEDIA_BUDGET_EXCEEDED"}:
        error = "VIDEO_BUDGET_EXHAUSTED"
    if step.get("provider_code") in {"AI_REQUEST_BUDGET_UNAVAILABLE", "AI_REQUEST_BUDGET_UNSUPPORTED", "AI_REQUEST_BUDGET_INVALID"}:
        error = "VIDEO_BUDGET_CAP_UNAVAILABLE"
    raise video_error(error, "The OpenAI media operation did not produce an authorized usable result")


def settle_pending(engine):
    settings = get_settings()
    for step in engine.progress.get("steps", {}).values():
        if _pending(step):
            _exchange(engine, step, settings, keep_result=False)


def provider_receipts(job):
    progress = (job.progress_json or {}) if job else {}
    result = []
    for name, step in progress.get("steps", {}).items():
        if step.get("kind") != KIND:
            continue
        receipt = step.get("receipt") or {}
        finance = {"billed_gt": None, "provider_usage": None,
                   "provider_billed_usd": None, "provider_cost_usd_estimate": None}
        result.append({
            "stage": step["stage"], "step": name, "request_key": step["correlation_id"], "status": step["state"],
            "provider": "openai",
            **{key: step["identity"][key] for key in ("requested_model", "request_body_sha256", "language", "voice")
               if key in step["identity"]},
            **({"error_code": step["provider_code"]} if step.get("provider_code") else {}),
            **receipt, "finance": {**finance, **receipt.get("finance", {})},
        })
    return result
