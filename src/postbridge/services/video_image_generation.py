"""Reconcile bounded GitSell image operations in their original video jobs."""

import base64
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from postbridge.config import get_settings
from postbridge.domain.errors import ExternalApiError, PostbridgeError
from postbridge.integrations.gitsell import image_generation as gateway
from postbridge.services.video_media import video_error

KIND = "gitsell_image"
SETTLEMENT_PENDING = "image_settlement_pending"
_NEEDS_SETTLEMENT = {"started", "unknown", "received"}
# GitSell finalizes interrupted operations after 30 minutes. Allow time for its maintenance tick.
_ACTIVE_READBACK = timedelta(minutes=35)


class WaitingForImageReadback(Exception):
    """Wait for a read-only lookup of the original request."""


def use_keyed_image(step: dict, base_url: str | None) -> bool:
    if step.get("kind") == KIND:
        return True
    # Older paid steps have no trustworthy instance binding. Never presume
    # that the historical correlation header was stored by the gateway.
    return step.get("state") in {None, "authorizing"} and gateway.is_gitsell_image_gateway(base_url)


def operation_payloads(progress: dict) -> list[dict]:
    return [
        {"step": name, "request_key": attempt["correlation_id"], "state": attempt["state"], "status": attempt["gateway_status"],
         "billed_gt": attempt.get("units"), "provider_request_id": attempt.get("external_request_id"),
         "provider_code": attempt.get("provider_code"), "artifact": attempt.get("artifact"),
         **({"retry_readback_status": attempt["retry_readback_status"]} if attempt.get("retry_readback_status") else {}),
         "asset_id": attempt.get("result", {}).get("asset_id")}
        for name, step in progress.get("steps", {}).items() if step.get("kind") == KIND
        for attempt in ([step["first_attempt"], step] if "first_attempt" in step else [step])
    ]


def _save(engine, *, financial=True):
    engine.progress[SETTLEMENT_PENDING] = any(
        step.get("kind") == KIND and step.get("state") in _NEEDS_SETTLEMENT
        for step in engine.progress["steps"].values()
    )
    engine.save(financial=financial)


def _base_url(settings) -> str:
    return (settings.ai_gateway_base_url or "").strip().rstrip("/")


def _error_code(step):
    if step["state"] == "expired":
        return "VIDEO_IMAGE_ARTIFACT_EXPIRED"
    if step["state"] == "invalid_result":
        return "VIDEO_AI_INVALID_IMAGE"
    if step["state"] == "rejected":
        return {
            "AI_REQUEST_BUDGET_EXCEEDED": "VIDEO_BUDGET_EXHAUSTED",
            "AI_REQUEST_BUDGET_UNSUPPORTED": "VIDEO_BUDGET_CAP_UNAVAILABLE",
            "AI_REQUEST_BUDGET_INVALID": "VIDEO_BUDGET_CAP_UNAVAILABLE",
        }.get(step.get("provider_code"), "VIDEO_IMAGE_GENERATION_REJECTED")
    return "VIDEO_AI_RECONCILIATION_REQUIRED"


def _identity_matches(step, units, provider_id) -> bool:
    return (
        (units is None or step.get("units", units) == units)
        and (not provider_id or step.get("external_request_id", provider_id) == provider_id)
    )


def _record_error(engine, step, error, *, from_readback=False):
    units = error.details.get("billed_gt")
    provider_id = error.details.get("external_request_id")
    if not _identity_matches(step, units, provider_id):
        step.update(state="unknown", gateway_status="receipt_mismatch")
    else:
        if type(units) is int and units >= 0:
            step["units"] = units
        if provider_id:
            step["external_request_id"] = provider_id
        if error.code == gateway.REJECTED:
            step.update(state="rejected", gateway_status="terminal_rejected", provider_code=error.details["provider_code"],
                        upstream_called=error.details.get("upstream_called"), rejection_readback=from_readback)
        elif error.code == gateway.EXPIRED:
            step.update(state="expired", gateway_status="artifact_expired")
        else:
            if error.code == gateway.PENDING:
                status = "in_progress"
            elif units is not None:
                status = "artifact_unverified"
            else:
                status = {401: "unauthorized", 403: "unauthorized", 404: "not_found"}.get(
                    error.details.get("status_code"), "unconfirmed"
                )
            step.update(state="unknown", gateway_status=status)
    _save(engine)


def _checkpoint(engine, step, receipt):
    units, provider_id = receipt.usage_tokens_charged, receipt.external_request_id
    if not _identity_matches(step, units, provider_id):
        step.update(state="unknown", gateway_status="receipt_mismatch")
        _save(engine)
        return
    if provider_id:
        step["external_request_id"] = provider_id
    step.update(
        state="received", gateway_status="succeeded", units=units,
        artifact={"sha256": sha256(receipt.data).hexdigest(),
                  "mime_type": receipt.content_type, "size_bytes": len(receipt.data)},
        image_response=base64.b64encode(receipt.data).decode("ascii"),
    )
    _save(engine)


def _lookup(engine, step, settings=None):
    settings = settings or get_settings()
    base = _base_url(settings)
    if sha256(base.encode()).hexdigest() != step["gateway_binding"]:
        step.update(state="unknown", gateway_status="instance_changed")
        _save(engine)
        return
    if not settings.ai_gateway_api_key:
        step.update(state="unknown", gateway_status="unauthorized")
        _save(engine)
        return
    try:
        receipt = gateway.read_image(base_url=base, api_key=settings.ai_gateway_api_key, request_key=step["correlation_id"])
    except ExternalApiError as error:
        _record_error(engine, step, error, from_readback=True)
    else:
        _checkpoint(engine, step, receipt)


def _store(engine, step, directory):
    asset_id = step["artifact_id"]
    restored = engine.restore_generated_image(asset_id)
    if not restored:
        encoded = step.get("image_response", "")
        try:
            raw = base64.b64decode(encoded, validate=True)
            if len(raw) != step["artifact"]["size_bytes"] or sha256(raw).hexdigest() != step["artifact"]["sha256"]:
                raise ValueError("Invalid checkpoint")
            restored = engine.store_generated_image(raw, asset_id, directory)
        except (ValueError, PostbridgeError) as error:
            step.update(state="invalid_result")
            step.pop("image_response", None)
            _save(engine)
            raise video_error("VIDEO_AI_INVALID_IMAGE", "The paid image could not be verified and stored") from error
    step.update(state="done", result=restored)
    step.pop("image_response", None)
    _save(engine)
    return restored


def _submit(engine, name, payload, artifact_id, settings, *, previous=None):
    base = _base_url(settings)
    if not settings.ai_gateway_api_key:
        raise video_error("VIDEO_IMAGE_GATEWAY_NOT_AUTHORIZED", "The image gateway token is unavailable")
    binding = sha256(base.encode()).hexdigest()
    if previous and previous["gateway_binding"] != binding:
        raise video_error("VIDEO_AI_RECONCILIATION_REQUIRED", "The original image gateway changed")
    engine.authorize()
    key = f"video:{engine.job_id}:{name}"
    step = {
        "kind": KIND, "state": "started", "gateway_status": "unconfirmed", "model": payload["model"],
        "correlation_id": f"{key}:retry-1" if previous else key, "artifact_id": artifact_id,
        "gateway_binding": binding, "submitted_at": datetime.now(UTC).isoformat(),
    }
    if previous:
        step["first_attempt"] = previous.copy()
    engine.progress["steps"][name] = step
    # Persist the new attempt identity and prior receipt before the one paid call.
    _save(engine, financial=False)
    try:
        receipt = gateway.generate_image(
            base_url=base, api_key=settings.ai_gateway_api_key, request_key=step["correlation_id"],
            timeout=min(180, settings.ai_image_generation_timeout_seconds), bounded=True,
            payload={**payload, "max_units": engine.progress["billing"]["limit_units"] - engine.spent()},
        )
    except ExternalApiError as error:
        _record_error(engine, step, error)
    else:
        _checkpoint(engine, step, receipt)
    return step


def _retry_is_confirmed(engine, step, settings, *, just_read):
    if (not engine.progress.get("stage_recovery") or step["state"] != "rejected" or "first_attempt" in step
            or type(step.get("units")) is not int or step["units"] != 0 or not step.get("external_request_id")
            or step.get("retry_readback_status") == "receipt_mismatch"):
        return False
    code = step.get("provider_code")
    if code != "IMAGE_UPSTREAM_ERROR" and not (
        code == "IMAGE_OPERATION_INTERRUPTED" and step.get("upstream_called") is False
    ):
        return False
    if just_read and step.get("rejection_readback"):
        return True
    base = _base_url(settings)
    if sha256(base.encode()).hexdigest() != step["gateway_binding"] or not settings.ai_gateway_api_key:
        return False
    try:
        gateway.read_image(base_url=base, api_key=settings.ai_gateway_api_key, request_key=step["correlation_id"])
    except ExternalApiError as error:
        details = error.details
        confirmed = (error.code == gateway.REJECTED and type(details.get("billed_gt")) is int
                     and details["billed_gt"] == 0 and details.get("external_request_id") == step["external_request_id"]
                     and details.get("provider_code") == code and details.get("upstream_called") == step.get("upstream_called"))
        if confirmed:
            step["rejection_readback"] = True
            return True
        if error.code not in {gateway.REJECTED, gateway.EXPIRED} and details.get("billed_gt") is None:
            step["retry_readback_status"] = "unconfirmed"
            _save(engine)
            return False
    step.update(state="unknown", gateway_status="receipt_mismatch", retry_readback_status="receipt_mismatch")
    _save(engine)
    return False


def generate_scene(engine, *, name, payload, artifact_id, directory):
    settings = get_settings()
    steps = engine.progress.setdefault("steps", {})
    step = steps.get(name)
    just_read = False
    if step and step.get("kind") == KIND:
        if step["state"] == "done":
            return step["result"]
        if step["state"] in {"started", "unknown"}:
            _lookup(engine, step, settings)
            just_read = True
    else:
        step = _submit(engine, name, payload, artifact_id, settings)
    if _retry_is_confirmed(engine, step, settings, just_read=just_read):
        from postbridge.services.video_stage_recovery import current_paid_recovery
        if current_paid_recovery(engine):
            step = _submit(engine, name, payload, artifact_id, settings, previous=step)
    if step["state"] == "received":
        return _store(engine, step, directory)
    if (step["state"] == "unknown" and step["gateway_status"] not in {"instance_changed", "unauthorized", "not_found"}
            and datetime.now(UTC) - datetime.fromisoformat(step["submitted_at"]) < _ACTIVE_READBACK):
        raise WaitingForImageReadback
    raise video_error(_error_code(step), f"The GitSell image operation is {step['gateway_status']}")


def settle_pending_images(engine):
    """Recover a submitted image financially, without restarting production."""
    for step in engine.progress.get("steps", {}).values():
        if step.get("kind") != KIND or step.get("state") not in _NEEDS_SETTLEMENT:
            continue
        if step["state"] in {"started", "unknown"}:
            _lookup(engine, step)
        if step["state"] == "received":
            with TemporaryDirectory(prefix="postbridge-video-image-") as directory:
                _store(engine, step, Path(directory))
