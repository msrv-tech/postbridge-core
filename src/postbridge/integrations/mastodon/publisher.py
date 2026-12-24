"""Publisher for Mastodon statuses."""

from __future__ import annotations

import time
from urllib.parse import quote

import httpx

from postbridge.api.schemas import MastodonCredentials
from postbridge.config import Settings, get_settings
from postbridge.domain.errors import ConfigurationError, ExternalApiError
from postbridge.domain.models import PostPayload
from postbridge.integrations.media_download import (
    article_media_error, article_media_type, download_media, media_urls, read_article_media,
)
from postbridge.integrations.text_rule.publish_text import MASTODON_LIMIT, MASTODON_URL_COST, mastodon_text

_VALID_VISIBILITY = {"public", "unlisted", "private", "direct"}
MASTODON_MAX_MEDIA_BYTES = 100 * 1024 * 1024
MASTODON_MAX_MEDIA_ITEMS = 4
_VIDEO_PROCESSING_WINDOW = 60.0
_MEDIA_POLL_INTERVAL = 2.0
_MEDIA_READ_TIMEOUT = 5.0


class MastodonPublisher:
    """Client for publishing text statuses to a Mastodon instance."""

    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()

    def publish_post(
        self,
        target_channel: str,
        payload: PostPayload,
        credentials: MastodonCredentials | None = None,
    ) -> str | None:
        creds = credentials or self._credentials_from_env()
        instance_url = (creds.instance_url or self.settings.mastodon_instance_url or "").rstrip("/")
        if not creds.access_token or not instance_url:
            raise ConfigurationError("Missing Mastodon access token or instance URL.")
        visibility = creds.visibility or self.settings.mastodon_visibility or "public"
        if visibility not in _VALID_VISIBILITY:
            raise ConfigurationError(
                "MASTODON_VISIBILITY must be one of: public, unlisted, private, direct."
            )
        dispatching = False
        try:
            with httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0)) as client:
                limit, url_cost = MASTODON_LIMIT, MASTODON_URL_COST
                if payload.article_media is not None and payload.link_url:
                    limit, url_cost = _instance_text_budget(client, instance_url)
                text = mastodon_text(payload.text, payload.link_url, limit=limit, url_cost=url_cost)
                media_ids = self._upload_media(
                    client=client,
                    instance_url=instance_url,
                    access_token=creds.access_token,
                    payload=payload,
                    target_channel=target_channel,
                )
                data: dict[str, str | list[str]] = {
                    "status": text,
                    "visibility": visibility,
                }
                if media_ids:
                    data["media_ids[]"] = media_ids
                dispatching = True
                response = client.post(
                    f"{instance_url}/api/v1/statuses",
                    headers={"Authorization": f"Bearer {creds.access_token}"},
                    data=data,
                )
                response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if not dispatching and payload.article_media is not None:
                status = exc.response.status_code
                if status in {401, 403}:
                    raise article_media_error("mastodon", "PERMISSION_REQUIRED",
                                              "Authorize the Mastodon connection with write:media") from exc
                raise article_media_error("mastodon", "UPLOAD_ERROR", f"Mastodon media request failed (HTTP {status})",
                                          retryable=status == 429 or status >= 500) from exc
            raise _mastodon_error(exc, target_channel) from exc
        except httpx.RequestError as exc:
            if not dispatching and payload.article_media is not None:
                raise article_media_error("mastodon", "UPLOAD_ERROR", "Could not prepare Mastodon media", retryable=True) from exc
            raise ExternalApiError(
                code="EXTERNAL_API_MASTODON_REQUEST_ERROR",
                message="Mastodon API transport error",
                source="mastodon",
                retryable=True,
                details={"target_channel": target_channel},
            ) from exc
        data_obj = response.json()
        status_id = data_obj.get("id") if isinstance(data_obj, dict) else None
        return str(status_id) if status_id is not None else None

    def _credentials_from_env(self) -> MastodonCredentials:
        return MastodonCredentials(
            access_token=self.settings.mastodon_access_token or "",
            instance_url=self.settings.mastodon_instance_url,
            visibility=self.settings.mastodon_visibility,
        )

    def _upload_media(
        self,
        *,
        client: httpx.Client,
        instance_url: str,
        access_token: str,
        payload: PostPayload,
        target_channel: str,
    ) -> list[str]:
        article = payload.article_media is not None
        urls = media_urls(payload, limit=MASTODON_MAX_MEDIA_ITEMS + int(article))
        if article:
            types = [article_media_type(payload, url, source="mastodon") for url in urls]
            if len(urls) > MASTODON_MAX_MEDIA_ITEMS or ("video/mp4" in types and len(types) > 1):
                raise article_media_error("mastodon", "UNSUPPORTED", "Mastodon accepts one video or up to four images")
        ids: list[str] = []
        auth = {"Authorization": f"Bearer {access_token}"}
        for url in urls:
            if article:
                media = read_article_media(payload, url, source="mastodon", max_bytes=MASTODON_MAX_MEDIA_BYTES)
            else:
                media = download_media(client, url, source="mastodon", target_channel=target_channel,
                                       max_bytes=MASTODON_MAX_MEDIA_BYTES)
            response = client.post(
                f"{instance_url}/api/v2/media",
                headers=auth,
                files={"file": (media.filename, media.data, media.content_type)},
            )
            response.raise_for_status()
            data_obj = response.json()
            media_id = data_obj.get("id") if isinstance(data_obj, dict) else None
            if media_id is None and article:
                raise article_media_error("mastodon", "UPLOAD_ERROR", "Mastodon did not acknowledge the attachment")
            if media_id is not None:
                if response.status_code == 202:
                    self._wait_for_media(
                        client, instance_url, auth, str(media_id),
                        video=(media.content_type or "").startswith("video/"),
                    )
                ids.append(str(media_id))
        return ids

    def _wait_for_media(self, client, instance_url, auth, media_id, *, video: bool):
        url = f"{instance_url}/api/v1/media/{quote(media_id, safe='')}"
        deadline = time.monotonic() + _VIDEO_PROCESSING_WINDOW if video else None
        poll_limit = 1 + int(_VIDEO_PROCESSING_WINDOW / _MEDIA_POLL_INTERVAL) if video else 6
        for attempt in range(poll_limit):
            timeout = _MEDIA_READ_TIMEOUT
            if deadline is not None:
                timeout = min(timeout, deadline - time.monotonic())
                if timeout <= 0:
                    break
            try:
                response = client.get(url, headers=auth, timeout=timeout)
            except httpx.RequestError:
                if not video:
                    raise
            else:
                status = response.status_code
                if status == 200:
                    if deadline is None or time.monotonic() <= deadline:
                        return
                    break
                if video and status == 429:
                    raise article_media_error(
                        "mastodon", "UPLOAD_ERROR", "Mastodon rate limited the attachment readiness check (HTTP 429)",
                    )
                # Once the upload is accepted, retry transient reads on this ID only.
                # A task retry would submit a new attachment.
                if not video or status < 500:
                    response.raise_for_status()
            if attempt + 1 < poll_limit:
                delay = _MEDIA_POLL_INTERVAL
                if deadline is not None:
                    delay = min(delay, max(0.0, deadline - time.monotonic()))
                time.sleep(delay)
        raise article_media_error("mastodon", "NOT_READY", "Mastodon did not finish processing the attachment")


def _instance_text_budget(client: httpx.Client, instance_url: str) -> tuple[int, int]:
    for version in ("v2", "v1"):
        try:
            response = client.get(f"{instance_url}/api/{version}/instance", timeout=5.0)
            if version == "v2" and response.status_code in {404, 410}:
                continue
            response.raise_for_status()
            configuration = response.json()["configuration"]["statuses"]
        except (KeyError, TypeError):
            continue
        except (httpx.HTTPError, ValueError):
            break
        if not isinstance(configuration, dict):
            continue
        maximum = configuration.get("max_characters")
        url_cost = configuration.get("characters_reserved_per_url")
        limit_present = type(maximum) is int and maximum > 0
        url_cost_present = type(url_cost) is int and url_cost > 0
        if limit_present or url_cost_present:
            return maximum if limit_present else MASTODON_LIMIT, url_cost if url_cost_present else MASTODON_URL_COST
    # Keep delivery compatible with instances that do not expose status limits.
    return MASTODON_LIMIT, MASTODON_URL_COST


def _mastodon_error(exc: httpx.HTTPStatusError, target_channel: str) -> ExternalApiError:
    message = str(exc)
    details: dict[str, object] = {
        "status_code": exc.response.status_code,
        "target_channel": target_channel,
    }
    try:
        body = exc.response.json()
        if isinstance(body, dict):
            details["mastodon_error"] = body
            message = str(body.get("error") or message)
    except Exception:
        pass
    return ExternalApiError(
        code="EXTERNAL_API_MASTODON_HTTP_ERROR",
        message=f"Mastodon API error: {message}",
        source="mastodon",
        retryable=exc.response.status_code in (408, 409, 425, 429, 500, 502, 503, 504),
        details=details,
    )
