"""Bounded GitSell OpenAI media client for the v1 operation receipt."""

import base64
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import re
from urllib.parse import quote

import httpx

from postbridge.ai.urls import join_openai_compatible_path
from postbridge.domain.errors import ExternalApiError
from postbridge.integrations.gitsell.image_generation import is_gitsell_image_gateway


VERSION = "gitsell.openai-media.v1"
IMAGE_MODEL = "gpt-image-2.6-flare"
SPEECH_MODEL = "gpt-realtime-2.1-mini"
VOICES = {"en-US": "marin", "ru-RU": "cedar"}
IMAGE_PROFILE = {"n": 1, "size": "1024x1536", "quality": "medium", "response_format": "b64_json"}
AUDIO_FORMAT = {"format": "pcm_s16le", "sample_rate": 24000, "channels": 1, "sample_width": 2, "mime_type": "audio/pcm"}
CAPABILITIES = "/v1/bounded/media/capabilities"
PATHS = {"image": "images/generations", "speech": "audio/generations"}
LIMITS = {"image": 12 * 1024 * 1024, "speech": 720_000}
STATES = {"in_progress", "succeeded", "terminal_rejected", "expired", "unknown"}
KEY = re.compile(r"[A-Za-z0-9._:-]{1,128}")
PROVIDER_ID = re.compile(r"[A-Za-z0-9._:-]{1,256}")


@dataclass(frozen=True)
class Receipt:
    status: str
    operation_id: str | None
    provider_refs: dict
    finance: dict
    upstream_called: bool | None
    error_code: str | None
    artifact: dict | None = None
    result: dict | None = None


def _error(code, message):
    return ExternalApiError(code=code, message=message, source="gitsell", retryable=False)


def body_digest(body):
    canonical = json.dumps([True, body], sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return sha256(canonical.encode()).hexdigest()


def validate_request(stage, body):
    max_units = body["max_units"]
    strings = {"prompt": 4096} if stage == "image" else {"text": 2048, "style": 512}
    profile = (all(body.get(key) == value for key, value in IMAGE_PROFILE.items()) if stage == "image" else
               VOICES.get(body["language"]) == body["voice"] and type(body["max_output_audio_ms"]) is int
               and 1 <= body["max_output_audio_ms"] <= 15_000)
    model = IMAGE_MODEL if stage == "image" else SPEECH_MODEL
    if (not profile or body["model"] != model or type(max_units) is not int or not 1 <= max_units <= 100_000_000
            or any(not isinstance(body[key], str) or not 0 < len(body[key].encode()) <= limit for key, limit in strings.items())
            or len(json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()) > 16_384):
        raise _error("VIDEO_GENERATION_PROFILE_INCOMPATIBLE", "The media request exceeds the admitted OpenAI profile")


def _exchange(method, path, *, base, token, timeout, limit, key=None, body=None):
    if not is_gitsell_image_gateway(base) or not token:
        raise _error("VIDEO_GENERATION_PROFILE_UNAVAILABLE", "The funded GitSell media route is unavailable")
    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
    if key is not None:
        if not KEY.fullmatch(key):
            raise ValueError("Invalid media operation key")
        headers["X-Correlation-Id"] = key
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            with client.stream(method, join_openai_compatible_path(base, path), headers=headers,
                               **({"json": body} if body is not None else {})) as response:
                raw = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    raw.extend(chunk)
                    if len(raw) > limit:
                        raise ValueError("Media response exceeds the permitted size")
                document = json.loads(raw)
                if not isinstance(document, dict):
                    raise ValueError("Media response must be an object")
                return response.status_code, response.headers.get("X-Request-ID"), document
    except (httpx.HTTPError, ValueError):
        raise _error("VIDEO_AI_RECONCILIATION_REQUIRED", "The GitSell media response could not be verified") from None


def _capability_profiles(settings):
    if not settings.video_openai_media_enabled:
        return {}
    try:
        status, _, receipt = _exchange("GET", CAPABILITIES, base=settings.ai_gateway_base_url,
                                        token=settings.ai_gateway_api_key, timeout=5, limit=65536)
    except ExternalApiError:
        return {}
    profiles = receipt.get("profiles")
    if (status != 200 or receipt.get("contract_version") != VERSION or receipt.get("upstream") != "openai"
            or not isinstance(profiles, dict)):
        return {}
    return profiles


def available_profiles(settings):
    profiles = _capability_profiles(settings)
    return {stage: model for stage, model in (("image", IMAGE_MODEL), ("speech", SPEECH_MODEL))
            if isinstance(profiles.get(stage), dict) and profiles[stage].get("available") is True
            and profiles[stage].get("model") == model}


def image_upper_bound(settings):
    image = _capability_profiles(settings).get("image")
    if isinstance(image, dict) and image.get("available") is True and image.get("model") == IMAGE_MODEL:
        bound = image.get("upper_bound_units")
        if type(bound) is int and 1 <= bound <= 100_000_000:
            return bound
    raise _error("VIDEO_GENERATION_PROFILE_UNAVAILABLE", "OpenAI image generation has no verified operation limit")


def _usd(value):
    if not isinstance(value, str) or len(value) > 40 or not re.fullmatch(r"\d+(?:\.\d+)?", value):
        return None
    try:
        return value if Decimal(value).is_finite() else None
    except InvalidOperation:
        return None


def _finance(body):
    value = body.get("finance")
    if not isinstance(value, dict):
        raise ValueError("Missing media finance")
    if "billed_gt" not in value or "billed_gt" not in body or "usage_tokens_charged" not in body:
        raise ValueError("Missing GT receipt fields")
    units = value["billed_gt"]
    if (units is not None and (type(units) is not int or units < 0)
            or any(type(body[key]) is not type(units) or body[key] != units for key in ("billed_gt", "usage_tokens_charged"))):
        raise ValueError("Inconsistent GT receipt")
    usage = value.get("provider_usage")
    dimensions = {}
    if isinstance(usage, dict) and all(isinstance(usage.get(key), str) and PROVIDER_ID.fullmatch(usage[key])
                                       for key in ("source", "unit")):
        dimensions = {key: usage[key] for key in ("source", "unit")}
        for group in ("input", "output"):
            if isinstance(usage.get(group), dict):
                dimensions[group] = {key: count for key, count in usage[group].items() if KEY.fullmatch(key)
                                     and (count is None or type(count) is int and count >= 0)}
    estimate = value.get("provider_cost_usd_estimate")
    if (not isinstance(estimate, dict) or estimate.get("currency") != "USD" or _usd(estimate.get("amount")) is None
            or not isinstance(estimate.get("tariff_version"), str) or not PROVIDER_ID.fullmatch(estimate["tariff_version"])):
        estimate = None
    else:
        estimate = {key: estimate[key] for key in ("amount", "currency", "tariff_version")}
    return {"billed_gt": units, "provider_usage": dimensions or None, "provider_billed_usd": _usd(value.get("provider_billed_usd")),
            "provider_cost_usd_estimate": estimate}


def _artifact(stage, document, max_audio_ms, transcript_text):
    artifact = document["artifact"]
    expected_mime = "image/png" if stage == "image" else "audio/pcm"
    size = artifact["size_bytes"]
    if (artifact["status"] != "available" or artifact["mime_type"] != expected_mime
            or type(size) is not int or not 0 < size <= LIMITS[stage]):
        raise ValueError("Media artifact has invalid metadata")
    if stage == "image":
        items = document["data"]
        if not isinstance(items, list) or len(items) != 1 or items[0]["mime_type"] != expected_mime:
            raise ValueError("Expected one inline PNG")
        encoded = items[0]["b64_json"]
        result = {"data": [{"b64_json": encoded, "mime_type": expected_mime}]}
    else:
        audio = document["audio"]
        if any(audio[key] != value or type(audio[key]) is not type(value) for key, value in AUDIO_FORMAT.items()):
            raise ValueError("Unsupported PCM format")
        encoded = audio["b64_pcm"]
        samples, duration = audio["sample_count"], audio["duration_ms"]
        transcript = audio["transcript"]
        if (size % 2 or type(samples) is not int or samples != size // 2 or type(duration) is not int
                or duration != (samples + 23) // 24 or not 1 <= duration <= max_audio_ms
                or not isinstance(transcript, str) or len(transcript.encode()) > 8192):
            raise ValueError("Unsupported PCM length or transcript")
        transcript_tokens = re.findall(r"\w+", transcript.casefold())
        if (not transcript_tokens or sha256(" ".join(transcript_tokens).encode()).hexdigest() != transcript_text):
            raise ValueError("The Realtime transcript differs from the requested narration")
        result = {"audio": {**AUDIO_FORMAT, "b64_pcm": encoded, "sample_count": samples, "duration_ms": duration}}
    if not isinstance(encoded, str) or len(encoded) != 4 * ((size + 2) // 3):
        raise ValueError("Inline media is missing")
    raw = base64.b64decode(encoded, validate=True)
    if len(raw) != size or sha256(raw).hexdigest() != artifact["sha256"]:
        raise ValueError("Inline media digest mismatch")
    if stage == "image" and (raw[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
                             or raw[16:24] != b"\x00\x00\x04\x00\x00\x00\x06\x00"):
        raise ValueError("The PNG is not the selected portrait size")
    return {key: artifact[key] for key in ("mime_type", "sha256", "size_bytes")}, result


def transcript_digest(text):
    return sha256(" ".join(re.findall(r"\w+", text.casefold())).encode()).hexdigest()


def read_operation(stage, *, base, token, key, expected, body=None, timeout=10):
    dispatch = body is not None
    path = (f"/v1/bounded/{PATHS[stage]}" if dispatch else f"/v1/{PATHS[stage]}/by-request/{quote(key, safe='')}")
    status, header_id, document = _exchange("POST" if dispatch else "GET", path, base=base, token=token,
                                          timeout=timeout, limit=4 * ((LIMITS[stage] + 2) // 3) + 65536,
                                          key=key if dispatch else None, body=body)
    detail = document.get("detail")
    code = detail.get("code") if isinstance(detail, dict) else None
    code = code if isinstance(code, str) and re.fullmatch(r"[A-Z0-9_]{1,80}", code) else None
    if dispatch and status in {400, 402, 413, 503} and "contract_version" not in document and code and detail.get("upstream_called") is False:
        return Receipt("terminal_rejected", None, {}, {"billed_gt": 0}, False, code)
    result_state = document.get("status")
    operation_id = document.get("gateway_operation_id")
    upstream = document.get("upstream_called")
    if (not isinstance(operation_id, str) or not KEY.fullmatch(operation_id) or document.get("id") != operation_id
            or header_id not in {None, operation_id} or (upstream is not None and type(upstream) is not bool)
            or document.get("contract_version") != VERSION or document.get("provider") != "openai"
            or document.get("stage") != stage or document.get("request_key") != key
            or not isinstance(result_state, str) or result_state not in STATES or status in {401, 403, 404, 409}
            or any(document.get(field) != expected[field] for field in
                   ("requested_model", "request_body_sha256", *(("language", "voice") if stage == "speech" else ())))):
        raise _error("VIDEO_AI_RECONCILIATION_REQUIRED", "The GitSell media receipt does not match the original operation")
    if not (status == 200 or status == 202 and dispatch and result_state == "in_progress"
            or status == 410 and result_state == "expired"
            or dispatch and 400 <= status < 600 and result_state in {"terminal_rejected", "unknown"}):
        raise _error("VIDEO_AI_RECONCILIATION_REQUIRED", "GitSell did not confirm the media outcome")
    refs = {field: document.get(field) for field in ("resolved_model_or_version", "provider_request_id", "provider_response_id")}
    try:
        if any(value is not None and (not isinstance(value, str) or not PROVIDER_ID.fullmatch(value)) for value in refs.values()):
            raise ValueError("Invalid provider reference")
        finance = _finance(document)
    except ValueError:
        raise _error("VIDEO_AI_RECONCILIATION_REQUIRED", "The media receipt has invalid accounting fields") from None
    if result_state != "succeeded":
        return Receipt(result_state, operation_id, refs, finance, upstream, code)
    if not refs["resolved_model_or_version"] or upstream is not True or finance["billed_gt"] is None:
        return Receipt("unknown", operation_id, refs, finance, upstream, code)
    try:
        artifact, result = _artifact(stage, document, expected.get("max_output_audio_ms"), expected.get("transcript_sha256"))
    except (KeyError, ValueError, TypeError, AttributeError, IndexError):
        return Receipt("invalid_result", operation_id, refs, finance, upstream, code)
    return Receipt("succeeded", operation_id, refs, finance, upstream, code, artifact, result)
