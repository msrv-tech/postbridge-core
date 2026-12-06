"""GitSell's caller-keyed, single inline image contract."""

import base64
import hashlib
import json
import re
from urllib.parse import quote, urlsplit

import httpx

from postbridge.ai.urls import join_openai_compatible_path
from postbridge.domain.errors import ExternalApiError
from postbridge.services.ai_image_generation import ImageGenerationResult

IMAGE_PATH = "/v1/images/generations"
BOUNDED_IMAGE_PATH = "/v1/bounded/images/generations"
MAX_ARTIFACT_BYTES = 12 * 1024 * 1024
_MAX_BODY = 4 * ((MAX_ARTIFACT_BYTES + 2) // 3) + 32 * 1024
UNKNOWN = "EXTERNAL_AI_IMAGE_RECONCILIATION_REQUIRED"
PENDING = "EXTERNAL_AI_IMAGE_PENDING"
REJECTED = "EXTERNAL_AI_IMAGE_REJECTED"
EXPIRED = "EXTERNAL_AI_IMAGE_ARTIFACT_EXPIRED"


def is_gitsell_image_gateway(base_url: str | None) -> bool:
    url = urlsplit(base_url or "")
    return (url.scheme == "https" and url.netloc in {"gitsell.ru", "gitsell.tech"}
            and url.path.rstrip("/") in {"", "/api", "/api/v1", "/v1"} and not url.query and not url.fragment)


def _error(code: str, message: str, **details) -> ExternalApiError:
    return ExternalApiError(code=code, message=message, source="gitsell", retryable=False, details=details)


def _exchange(method: str, path: str, *, base_url: str, api_key: str | None, request_key: str,
              timeout: float, payload: dict | None = None) -> ImageGenerationResult:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if method == "POST":
        headers["X-Correlation-Id"] = request_key
    status_code = None
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            with client.stream(method, join_openai_compatible_path(base_url, path), headers=headers,
                               **({"json": payload} if payload is not None else {})) as response:
                status_code = response.status_code
                raw = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    raw.extend(chunk)
                    if len(raw) > _MAX_BODY:
                        raise ValueError("image receipt is too large")
        body = json.loads(raw)
    except (httpx.HTTPError, ValueError):
        raise _error(UNKNOWN, "The image operation needs read-only reconciliation", status_code=status_code) from None

    if not isinstance(body, dict) or body.get("request_key") != request_key:
        raise _error(UNKNOWN, "GitSell did not confirm the requested image operation", status_code=status_code)
    status = body.get("status")
    provider_id = body.get("id")
    if not isinstance(provider_id, str) or not re.fullmatch(r"[a-fA-F0-9]{32}", provider_id):
        provider_id = None
    if status == "in_progress" and status_code in (200, 202):
        raise _error(PENDING, "GitSell is still processing the image", external_request_id=provider_id)
    units = body.get("billed_gt")
    if type(units) is not int or units < 0:
        raise _error(UNKNOWN, "GitSell did not confirm the image charge")
    if status == "terminal_rejected" and (status_code == 200 or method == "POST" and 400 <= status_code < 600):
        detail = body.get("detail")
        provider_code = detail.get("code") if isinstance(detail, dict) else None
        if not isinstance(provider_code, str) or not re.fullmatch(r"[A-Z0-9_]{1,80}", provider_code):
            provider_code = "IMAGE_REQUEST_REJECTED"
        raise _error(REJECTED, "GitSell rejected the image operation", provider_code=provider_code,
                     billed_gt=units, status_code=status_code, external_request_id=provider_id,
                     upstream_called=detail.get("upstream_called") if isinstance(detail, dict) else None)
    if status != "succeeded" or status_code not in (200, 410):
        raise _error(UNKNOWN, "GitSell did not confirm a terminal image operation", status_code=status_code)

    artifact = body.get("artifact")
    if status_code == 410 and isinstance(artifact, dict) and artifact.get("status") == "expired":
        raise _error(EXPIRED, "The paid image is no longer available from GitSell", billed_gt=units,
                     external_request_id=provider_id)
    try:
        items = body["data"]
        if not isinstance(items, list) or len(items) != 1 or artifact["status"] != "available":
            raise ValueError("expected one inline image")
        mime = artifact["mime_type"]
        size = artifact["size_bytes"]
        encoded = items[0]["b64_json"]
        if (mime not in {"image/jpeg", "image/png", "image/webp"} or items[0].get("mime_type") != mime
                or type(size) is not int or not 0 < size <= MAX_ARTIFACT_BYTES
                or not isinstance(encoded, str) or len(encoded) != 4 * ((size + 2) // 3)):
            raise ValueError("image type or size is invalid")
        data = base64.b64decode(encoded, validate=True)
        if len(data) != size or hashlib.sha256(data).hexdigest() != artifact["sha256"]:
            raise ValueError("image artifact integrity mismatch")
    except (ValueError, KeyError, TypeError, AttributeError):
        raise _error(UNKNOWN, "GitSell confirmed the charge but the image could not be verified",
                     billed_gt=units, external_request_id=provider_id) from None
    return ImageGenerationResult(data, mime, units, external_request_id=provider_id)


def generate_image(*, base_url: str, api_key: str | None, request_key: str, timeout: float, payload: dict,
                   bounded: bool = False):
    return _exchange("POST", BOUNDED_IMAGE_PATH if bounded else IMAGE_PATH, base_url=base_url,
                     api_key=api_key, request_key=request_key, timeout=timeout,
                     payload={**payload, "n": 1, "response_format": "b64_json"})


def read_image(*, base_url: str, api_key: str | None, request_key: str):
    return _exchange("GET", f"{IMAGE_PATH}/by-request/{quote(request_key, safe='')}", base_url=base_url,
                     api_key=api_key, request_key=request_key, timeout=10)
