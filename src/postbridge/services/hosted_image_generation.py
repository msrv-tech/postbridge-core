"""Platform-controlled image dispatch and readback for committed Hosted media jobs."""

import base64
from hashlib import sha256

from postbridge.config import get_settings
from postbridge.domain.errors import ExternalApiError, ValidationError
from postbridge.integrations.gitsell import openai_media
from postbridge.integrations.gitsell.image_generation import UNKNOWN, PENDING, generate_image, read_image, is_gitsell_image_gateway
from postbridge.services.ai_image_generation import ImageGenerationResult
from postbridge.services.video_generation_profiles import GOOGLE_IMAGE


DECISION_KEY = "_platform_image_dispatch"


def _gateway_binding(base, credential):
    return sha256(f"{base.strip().rstrip('/')}\x00{credential}".encode()).hexdigest()


def prepare(receipt, prompt):
    settings = get_settings()
    mode = receipt.get("generation_mode")
    if (not isinstance(mode, dict) or mode.get("mode") not in ("openai", "gemini")
            or type(mode.get("revision")) is not int or mode["revision"] < 0):
        raise ValidationError(code="MEDIA_GENERATION_MODE_UNAVAILABLE", message="The platform image mode could not be verified")
    if not is_gitsell_image_gateway(settings.ai_gateway_base_url) or not settings.ai_gateway_api_key:
        raise ValidationError(code="MEDIA_GENERATION_MODE_UNAVAILABLE", message="The platform image gateway is unavailable")
    decision = {"mode": mode["mode"], "revision": mode["revision"],
                "gateway_binding": _gateway_binding(settings.ai_gateway_base_url, settings.ai_gateway_api_key)}
    if mode["mode"] == "gemini":
        body = {"prompt": prompt, "model": GOOGLE_IMAGE, "size": settings.ai_image_generation_size}
        return decision, body
    suffix = "\nUse a portrait composition. Return the image without readable text."
    prompt = prompt.encode()[:4096 - len(suffix.encode())].decode(errors="ignore").rstrip() + suffix
    body = {"model": openai_media.IMAGE_MODEL, **openai_media.IMAGE_PROFILE, "prompt": prompt,
            "max_units": openai_media.image_upper_bound(settings)}
    openai_media.validate_request("image", body)
    return {**decision, "max_units": body["max_units"],
            "request_body_sha256": openai_media.body_digest(body)}, body


def exchange(job_id, decision, base, *, body=None, known_units=None, operation_id=None):
    settings = get_settings()
    if not settings.ai_gateway_api_key or _gateway_binding(base, settings.ai_gateway_api_key) != decision["gateway_binding"]:
        raise ValidationError(code=UNKNOWN, message="The original image gateway or payer is unavailable")
    timeout = float(settings.ai_image_generation_timeout_seconds)
    if decision["mode"] == "gemini":
        if body is None:
            result = read_image(base_url=base, api_key=settings.ai_gateway_api_key, request_key=job_id)
        else:
            result = generate_image(base_url=base, api_key=settings.ai_gateway_api_key,
                                    request_key=job_id, timeout=timeout, payload=body)
        if ((operation_id is not None and result.external_request_id != operation_id)
                or (known_units is not None and result.usage_tokens_charged != known_units)):
            raise ValidationError(code=UNKNOWN, message="The image receipt conflicts with the original operation")
        return ImageGenerationResult(result.data, result.content_type, result.usage_tokens_charged,
                                     result.external_request_id, audit={"gateway_operation_id": result.external_request_id})
    identity = {"requested_model": openai_media.IMAGE_MODEL, "request_body_sha256": decision["request_body_sha256"]}
    try:
        receipt = openai_media.read_operation("image", base=base, token=settings.ai_gateway_api_key,
            key=job_id, expected=identity, body=body, timeout=timeout if body is not None else 10)
    except ExternalApiError as exc:
        raise ValidationError(code=UNKNOWN, message="The original OpenAI image operation needs readback") from exc
    amount = receipt.finance.get("billed_gt")
    details = {"gateway_operation_id": receipt.operation_id, "finance": receipt.finance, **receipt.provider_refs}
    if ((operation_id is not None and receipt.operation_id != operation_id)
            or (amount is not None and known_units is not None and amount != known_units)):
        raise ValidationError(code=UNKNOWN, message="The image receipt conflicts with the original operation")
    if amount is not None:
        details["billed_gt"] = amount
        if amount > decision["max_units"]:
            raise ValidationError(code="MEDIA_GENERATION_BOUND_VIOLATED",
                                  message="GitSell reported a charge above the admitted image ceiling", details=details)
    elif receipt.status not in {"in_progress", "unknown"}:
        raise ValidationError(code=UNKNOWN, message="GitSell did not confirm the original image charge", details=details)
    if receipt.status == "succeeded":
        raw = base64.b64decode(receipt.result["data"][0]["b64_json"], validate=True)
        return ImageGenerationResult(raw, "image/png", amount, receipt.operation_id, audit=details)
    code = {
        "in_progress": PENDING,
        "unknown": UNKNOWN,
        "expired": "MEDIA_GENERATION_ARTIFACT_EXPIRED",
        "invalid_result": "MEDIA_GENERATION_ARTIFACT_INVALID",
        "terminal_rejected": receipt.error_code or "MEDIA_GENERATION_REJECTED",
    }[receipt.status]
    raise ValidationError(code=code, message="The original OpenAI image operation did not return a usable image", details=details)
