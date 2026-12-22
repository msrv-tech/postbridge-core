"""Publisher for X posts through X API v2."""

from __future__ import annotations

import logging
import re

import httpx

from postbridge.api.schemas import XCredentials
from postbridge.config import Settings, get_settings
from postbridge.domain.errors import ConfigurationError, ExternalApiError
from postbridge.domain.models import PostPayload
from postbridge.integrations.media_download import article_media_error, article_media_type, download_media, media_urls, read_article_media
from postbridge.integrations.text_rule.publish_text import x_text

logger = logging.getLogger(__name__)

X_API_BASE = "https://api.x.com"
X_MAX_MEDIA_BYTES = 512 * 1024 * 1024
X_MAX_MEDIA_ITEMS = 4


class XPublisher:
    """Client for publishing text posts to X."""

    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()

    def publish_post(
        self,
        target_channel: str,
        payload: PostPayload,
        credentials: XCredentials | None = None,
    ) -> str | None:
        creds = credentials or self._credentials_from_env()
        if not creds.access_token:
            raise ConfigurationError("Missing X access token for publishing.", details={"publication_outcome": "not_sent"})
        headers = {
            "Authorization": f"Bearer {creds.access_token}",
            "Content-Type": "application/json",
        }
        text = x_text(payload.text, payload.link_url)
        dispatch_started = False
        try:
            with httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0)) as client:
                media_ids = self._upload_media(
                    client=client,
                    headers=headers,
                    payload=payload,
                    target_channel=target_channel,
                )
                body: dict[str, object] = {"text": text}
                if media_ids:
                    body["media"] = {"media_ids": media_ids}
                dispatch_started = True
                response = client.post(
                    f"{X_API_BASE}/2/tweets",
                    headers=headers,
                    json=body,
                )
                response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise _x_error(exc, target_channel, before_dispatch=not dispatch_started) from None
        except httpx.RequestError:
            raise ExternalApiError(
                code="EXTERNAL_API_X_REQUEST_ERROR",
                message="X API transport error",
                source="x",
                retryable=True,
                details=_error_details(target_channel, before_dispatch=not dispatch_started),
            ) from None
        except ExternalApiError as exc:
            if not dispatch_started:
                # Legacy URL download errors can include a signed media URL.
                exc.details.pop("media_url", None)
                exc.details["publication_outcome"] = "not_sent"
            raise
        try:
            data_obj = response.json()
        except ValueError:
            return None
        data = data_obj.get("data") if isinstance(data_obj, dict) else None
        post_id = data.get("id") if isinstance(data, dict) else None
        return str(post_id) if type(post_id) in (str, int) and str(post_id).strip() else None

    def _credentials_from_env(self) -> XCredentials:
        return XCredentials(access_token=self.settings.x_access_token or "")

    def _upload_media(
        self,
        *,
        client: httpx.Client,
        headers: dict[str, str],
        payload: PostPayload,
        target_channel: str,
    ) -> list[str]:
        ids: list[str] = []
        article = payload.article_media is not None
        urls = media_urls(payload, limit=X_MAX_MEDIA_ITEMS + int(article))
        if article and (len(urls) > X_MAX_MEDIA_ITEMS
                        or any(article_media_type(payload, url, source="x") == "video/mp4" for url in urls)):
            raise article_media_error("x", "UNSUPPORTED", "This X connection requires a separate video upload flow for MP4")
        for url in urls:
            if article:
                media = read_article_media(payload, url, source="x", max_bytes=5_000_000)
            else:
                media = download_media(client, url, source="x", target_channel=target_channel,
                                       max_bytes=X_MAX_MEDIA_BYTES)
            mime_type = media.content_type.split(";", 1)[0].strip().lower()
            category = "tweet_gif" if mime_type == "image/gif" else "tweet_image"
            response = client.post(
                f"{X_API_BASE}/2/media/upload",
                headers={"Authorization": headers["Authorization"]},
                data={"media_category": category} if mime_type.startswith("image/") else None,
                files={"media": (media.filename, media.data, media.content_type)},
            )
            if article and response.status_code in {401, 403}:
                raise article_media_error("x", "PERMISSION_REQUIRED", "Reconnect X with media upload access")
            response.raise_for_status()
            try:
                data_obj = response.json()
            except ValueError:
                data_obj = None
            data = data_obj.get("data") if isinstance(data_obj, dict) else None
            media_id = (
                data.get("id")
                if isinstance(data, dict)
                else data_obj.get("media_id_string") if isinstance(data_obj, dict) else None
            )
            if type(media_id) in (str, int) and str(media_id).strip():
                ids.append(str(media_id))
            else:
                raise article_media_error("x", "UPLOAD_ERROR", "X did not acknowledge a media attachment")
        return ids


def _error_details(target_channel: str, *, before_dispatch: bool) -> dict[str, object]:
    details: dict[str, object] = {"target_channel": target_channel}
    if before_dispatch:
        details["publication_outcome"] = "not_sent"
    return details


_X_ERROR_PREFIXES = ("https://api.x.com/2/problems/", "https://api.twitter.com/2/problems/")
_X_PROBLEM_TYPES = frozenset({
    "client-forbidden", "client-not-enrolled", "credits-depleted", "disallowed-resource",
    "invalid-request", "not-authorized-for-resource", "resource-not-found",
    "unsupported-authentication", "usage-capped", "operational-disconnect", "rate-limit-exceeded",
})
_X_REQUEST_ID = re.compile(r"(?:[a-fA-F0-9]{8,64}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})")


def _response_metadata(response: httpx.Response) -> dict[str, object]:
    result: dict[str, object] = {}
    for header in ("x-request-id", "x-transaction-id"):
        candidate = response.headers.get(header, "")
        if _X_REQUEST_ID.fullmatch(candidate):
            result["provider_request_id"] = candidate
            break
    if len(response.content) > 16384:
        return result
    try:
        body = response.json()
    except ValueError:
        return result
    if not isinstance(body, dict):
        return result
    problem_type = body.get("type")
    if isinstance(problem_type, str):
        for prefix in _X_ERROR_PREFIXES:
            problem = problem_type.removeprefix(prefix)
            if problem in _X_PROBLEM_TYPES:
                result["provider_problem"] = problem
                break
    errors = body.get("errors")
    entries = [body, *(errors[:8] if isinstance(errors, list) else [])]
    codes = sorted({entry["code"] for entry in entries if isinstance(entry, dict)
                    and type(entry.get("code")) is int and 0 <= entry["code"] <= 99999})
    if codes:
        result["provider_codes"] = codes
    return result


def _x_error(exc: httpx.HTTPStatusError, target_channel: str, *, before_dispatch: bool) -> ExternalApiError:
    status = exc.response.status_code
    details = _error_details(target_channel, before_dispatch=before_dispatch)
    stage = "media_upload" if before_dispatch else "create_post"
    metadata = _response_metadata(exc.response)
    details.update(status_code=status, provider_stage=stage, **metadata)
    logger.warning("x_api_http_error stage=%s status=%d problem=%s codes=%s request_id=%s",
                   stage, status, metadata.get("provider_problem"), metadata.get("provider_codes"),
                   metadata.get("provider_request_id"))
    return ExternalApiError(
        code="EXTERNAL_API_X_HTTP_ERROR",
        message=f"X API returned HTTP {status}",
        source="x",
        retryable=status in (408, 409, 425, 429, 500, 502, 503, 504),
        details=details,
    )
