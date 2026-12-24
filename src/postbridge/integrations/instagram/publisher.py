"""Publisher for Instagram Business content through Meta Graph API."""

from __future__ import annotations

import re
import time

import httpx

from postbridge.api.schemas import InstagramCredentials
from postbridge.config import Settings, get_settings
from postbridge.domain.errors import ConfigurationError, ExternalApiError
from postbridge.domain.models import PostPayload
from postbridge.infrastructure.media_storage import instagram_reel_key_identity
from postbridge.integrations.instagram.rule_post_text import INSTAGRAM_CAPTION_LIMIT
from postbridge.integrations.media_download import article_media_error, article_media_type, media_urls

INSTAGRAM_GRAPH_BASE = "https://graph.facebook.com"
INSTAGRAM_MAX_CAROUSEL_ITEMS = 10
INSTAGRAM_CONTAINER_POLL_ATTEMPTS = 12
INSTAGRAM_CONTAINER_POLL_DELAY_SECONDS = 5.0
_TRACE_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{8,64}")


def _trim_caption(text: str) -> str:
    value = (text or "").strip()
    if len(value) <= INSTAGRAM_CAPTION_LIMIT:
        return value
    return value[: INSTAGRAM_CAPTION_LIMIT - 1].rstrip() + "..."


def _instagram_user_id(target_channel: str, credentials: InstagramCredentials) -> str:
    raw = (credentials.instagram_user_id or target_channel or "").strip()
    if raw.startswith("instagram/"):
        raw = raw.rsplit("/", 1)[-1].strip()
    if not raw:
        raise ConfigurationError(
            "Instagram target_channel or credentials.instagram_user_id is required."
        )
    return raw


def _uncertain_reel_container() -> ExternalApiError:
    return ExternalApiError(
        code="EXTERNAL_API_INSTAGRAM_CONTAINER_UNKNOWN",
        message="Instagram Reel container status is unknown; reconcile before sending again.",
        source="instagram", retryable=False, details={"publication_outcome": "unknown"},
    )


class InstagramPublisher:
    """Client for publishing Instagram Business feed media."""

    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()

    def publish_video(self, target_channel, payload, credentials, delivery):
        from postbridge.services.video_delivery_state import DeliveryPending, VideoDeliveryReceipt, check_response, unknown
        creds = credentials or self._credentials_from_env()
        user_id = _instagram_user_id(target_channel, creds)
        if user_id != target_channel.removeprefix("instagram/"):
            raise ConfigurationError("Connect publishing credentials for this Instagram account")
        if not creds.access_token or payload.publication_format != "reel" or len(payload.text) > INSTAGRAM_CAPTION_LIMIT:
            raise ConfigurationError("Review this Instagram Reel and connect its publishing credentials")
        version = creds.graph_api_version or self.settings.meta_graph_api_version
        base = f"{INSTAGRAM_GRAPH_BASE}/{version}"
        try:
            with httpx.Client(timeout=httpx.Timeout(90, connect=15), follow_redirects=False,
                    headers={"Authorization": f"Bearer {creds.access_token}"}) as client:
                state = delivery.state
                if not state or state.get("phase") == "rejected":
                    delivery.save(phase="creating")
                    create = client.post(f"{base}/{user_id}/media", data={"media_type": "REELS",
                        "video_url": payload.media_url, "caption": payload.text, "share_to_feed": "true"})
                    if 400 <= create.status_code < 500 and create.status_code not in {408, 409, 425}:
                        delivery.save(phase="rejected")
                    check_response(create, "instagram")
                    container_id = create.json().get("id")
                    if not isinstance(container_id, str) or not container_id.isdigit():
                        raise unknown("instagram")
                    delivery.save(phase="processing", container_id=container_id)
                state = delivery.state
                if state.get("phase") == "creating":
                    raise unknown("instagram", "The container response was lost; no automatic recreation is allowed")
                if state.get("external_id"):
                    return self._video_receipt(client, base, creds.access_token, delivery)
                result = client.get(f"{base}/{state['container_id']}", params={"fields": "status_code"})
                check_response(result, "instagram")
                status = str(result.json().get("status_code") or "").upper()
                if status in {"ERROR", "EXPIRED"}:
                    raise ExternalApiError(code="EXTERNAL_API_INSTAGRAM_CONTAINER_ERROR", message="Instagram could not process the Reel",
                        source="instagram", retryable=False, details={})
                if state.get("phase") == "publishing" or status == "PUBLISHED":
                    raise unknown("instagram", "Instagram may have published this Reel; verify the destination before any resend")
                if status != "FINISHED":
                    raise DeliveryPending()
                delivery.save(phase="publishing")
                publish = client.post(f"{base}/{user_id}/media_publish", data={"creation_id": state["container_id"]})
                if 400 <= publish.status_code < 500 and publish.status_code not in {408, 409, 425}:
                    delivery.save(phase="processing")  # Explicit rejection: same container can be checked again.
                check_response(publish, "instagram")
                media_id = publish.json().get("id")
                if not isinstance(media_id, str) or not media_id.isdigit():
                    raise unknown("instagram")
                delivery.save(phase="published", external_id=media_id)
                return self._video_receipt(client, base, creds.access_token, delivery)
        except httpx.RequestError:
            raise unknown("instagram") from None

    def _video_receipt(self, client, base, token, delivery):
        from postbridge.services.video_delivery_state import VideoDeliveryReceipt
        from urllib.parse import urlparse
        state = delivery.state
        if not state.get("external_url"):
            try:
                response = client.get(f"{base}/{state['external_id']}", params={"fields": "permalink"}, headers={"Authorization": f"Bearer {token}"})
                url = response.json().get("permalink") if response.is_success else None
                parsed = urlparse(url or "")
                if parsed.scheme == "https" and parsed.hostname in {"www.instagram.com", "instagram.com"} and not parsed.username and not parsed.password:
                    delivery.save(external_url=url)
            except (httpx.RequestError, ValueError):
                pass  # The published media ID is already authoritative; never resend for a missing link.
        return VideoDeliveryReceipt(state["external_id"], state.get("external_url"))

    def publish_post(
        self,
        target_channel: str,
        payload: PostPayload,
        credentials: InstagramCredentials | None = None,
    ) -> str | None:
        creds = credentials or self._credentials_from_env()
        if not creds.access_token:
            raise ConfigurationError("Missing Instagram access token for publishing.")
        user_id = _instagram_user_id(target_channel, creds)
        version = creds.graph_api_version or self.settings.meta_graph_api_version
        article = payload.article_media is not None
        urls = media_urls(payload, limit=INSTAGRAM_MAX_CAROUSEL_ITEMS + int(article))
        if not urls:
            raise ConfigurationError("Instagram publishing requires an image or video media_url.")
        if article and len(urls) > INSTAGRAM_MAX_CAROUSEL_ITEMS:
            raise article_media_error("instagram", "UNSUPPORTED", "The article exceeds Instagram's carousel limit")
        videos = {url for url in urls if (article_media_type(payload, url, source="instagram") == "video/mp4"
                  if article else _is_video_url(url))}
        if article and videos and len(urls) != 1:
            raise article_media_error("instagram", "UNSUPPORTED", "Send one MP4 for an Instagram Reel")
        managed_video = payload.article_media[urls[0]] if article and videos else None
        leased_reel = managed_video is not None and instagram_reel_key_identity(managed_video.object_key) is not None
        creation_id = None
        dispatching = False
        try:
            with httpx.Client(timeout=httpx.Timeout(90.0, connect=15.0)) as client:
                creation_id = self._create_container(
                    client=client,
                    version=version,
                    user_id=user_id,
                    urls=urls,
                    videos=videos,
                    caption=_trim_caption(payload.text),
                    token=creds.access_token,
                    target_channel=target_channel,
                )
                if leased_reel and not creation_id.isdigit():
                    raise _uncertain_reel_container()
                self._wait_for_container(
                    client=client,
                    version=version,
                    creation_id=creation_id,
                    token=creds.access_token,
                    target_channel=target_channel,
                    leased_reel=leased_reel,
                )
                dispatching = True
                publish = client.post(
                    f"{INSTAGRAM_GRAPH_BASE}/{version}/{user_id}/media_publish",
                    data={"creation_id": creation_id, "access_token": creds.access_token},
                )
                publish.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if article and not dispatching:
                status = exc.response.status_code
                if leased_reel:
                    if creation_id is not None or not 400 <= status < 500 or status in {408, 409, 425, 429}:
                        raise _uncertain_reel_container() from exc
                    raise article_media_error(
                        "instagram", "PREPARE_ERROR", f"Instagram Reel container creation was rejected (HTTP {status})",
                    ) from exc
                raise article_media_error("instagram", "PREPARE_ERROR", f"Instagram media preparation failed (HTTP {status})",
                                          retryable=status == 429 or status >= 500) from exc
            raise _instagram_error(exc, target_channel) from exc
        except httpx.RequestError as exc:
            if leased_reel and not dispatching:
                raise _uncertain_reel_container() from exc
            if article and not dispatching:
                raise article_media_error("instagram", "PREPARE_ERROR", "Could not prepare Instagram media", retryable=True) from exc
            raise ExternalApiError(
                code="EXTERNAL_API_INSTAGRAM_REQUEST_ERROR",
                message="Instagram Graph API transport error",
                source="instagram",
                retryable=True,
                details={"target_channel": target_channel},
            ) from exc
        except ExternalApiError as exc:
            if leased_reel and exc.code == "EXTERNAL_API_INSTAGRAM_CREATE_ERROR":
                raise _uncertain_reel_container() from exc
            raise
        except ValueError as exc:
            if leased_reel and not dispatching:
                raise _uncertain_reel_container() from exc
            raise
        data_obj = publish.json()
        post_id = data_obj.get("id") if isinstance(data_obj, dict) else None
        return str(post_id) if post_id is not None else None

    def _create_container(
        self,
        *,
        client: httpx.Client,
        version: str,
        user_id: str,
        urls: list[str],
        videos: set[str],
        caption: str,
        token: str,
        target_channel: str,
    ) -> str:
        if len(urls) == 1:
            creation_id = self._post_media_container(
                client=client,
                version=version,
                user_id=user_id,
                data={
                    "caption": caption,
                    "access_token": token,
                    **({"media_type": "REELS"} if urls[0] in videos else {}),
                    ("video_url" if urls[0] in videos else "image_url"): urls[0],
                },
                target_channel=target_channel,
            )
            return creation_id

        children: list[str] = []
        for url in urls:
            if url in videos:
                raise ConfigurationError(
                    "Instagram carousel publishing supports image URLs in Core today."
                )
            child_id = self._post_media_container(
                client=client,
                version=version,
                user_id=user_id,
                data={
                    "image_url": url,
                    "is_carousel_item": "true",
                    "access_token": token,
                },
                target_channel=target_channel,
            )
            self._wait_for_container(
                client=client,
                version=version,
                creation_id=child_id,
                token=token,
                target_channel=target_channel,
            )
            children.append(child_id)
        return self._post_media_container(
            client=client,
            version=version,
            user_id=user_id,
            data={
                "media_type": "CAROUSEL",
                "children": ",".join(children),
                "caption": caption,
                "access_token": token,
            },
            target_channel=target_channel,
        )

    def _post_media_container(
        self,
        *,
        client: httpx.Client,
        version: str,
        user_id: str,
        data: dict[str, str],
        target_channel: str,
    ) -> str:
        create = client.post(
            f"{INSTAGRAM_GRAPH_BASE}/{version}/{user_id}/media",
            data=data,
        )
        if create.status_code == 400 and "image_url" in data:
            raise _photo_container_rejection(create)
        create.raise_for_status()
        create_data = create.json()
        creation_id = create_data.get("id") if isinstance(create_data, dict) else None
        if not creation_id:
            raise ExternalApiError(
                code="EXTERNAL_API_INSTAGRAM_CREATE_ERROR",
                message="Instagram media container response did not include id.",
                source="instagram",
                retryable=False,
                details={"target_channel": target_channel, "publication_outcome": "not_sent"},
            )
        return str(creation_id)

    def _wait_for_container(
        self,
        *,
        client: httpx.Client,
        version: str,
        creation_id: str,
        token: str,
        target_channel: str,
        leased_reel: bool = False,
    ) -> None:
        for attempt in range(INSTAGRAM_CONTAINER_POLL_ATTEMPTS):
            response = client.get(
                f"{INSTAGRAM_GRAPH_BASE}/{version}/{creation_id}",
                params={"fields": "status_code", "access_token": token},
            )
            response.raise_for_status()
            data = response.json()
            status = str(data.get("status_code") or "").upper() if isinstance(data, dict) else ""
            if status == "FINISHED":
                return
            if status == "PUBLISHED":
                raise ExternalApiError(
                    code="EXTERNAL_API_INSTAGRAM_DELIVERY_UNKNOWN",
                    message="Instagram already marks this container as published; reconcile before sending again.",
                    source="instagram", retryable=False, details={"target_channel": target_channel},
                )
            if status in {"ERROR", "EXPIRED"}:
                details = {"target_channel": target_channel, "creation_id": creation_id, "publication_outcome": "not_sent"}
                if leased_reel:
                    details["provider_media_terminal"] = True
                raise ExternalApiError(
                    code="EXTERNAL_API_INSTAGRAM_CONTAINER_ERROR",
                    message="Instagram media container processing failed.",
                    source="instagram",
                    retryable=False,
                    details=details,
                )
            if attempt + 1 < INSTAGRAM_CONTAINER_POLL_ATTEMPTS:
                time.sleep(INSTAGRAM_CONTAINER_POLL_DELAY_SECONDS)
        if leased_reel:
            raise _uncertain_reel_container()
        raise ExternalApiError(
            code="EXTERNAL_API_INSTAGRAM_CONTAINER_TIMEOUT",
            message="Instagram media container was not ready before the publish timeout.",
            source="instagram",
            retryable=True,
            details={"target_channel": target_channel, "creation_id": creation_id, "publication_outcome": "not_sent"},
        )

    def _credentials_from_env(self) -> InstagramCredentials:
        return InstagramCredentials(
            access_token=self.settings.instagram_access_token or "",
            instagram_user_id=self.settings.instagram_user_id,
            graph_api_version=self.settings.meta_graph_api_version,
        )


def _is_video_url(url: str) -> bool:
    path = url.lower().split("?", 1)[0]
    return path.endswith((".mp4", ".mov", ".m4v"))


def _photo_container_rejection(response: httpx.Response) -> ExternalApiError:
    details: dict[str, object] = {
        "publication_outcome": "not_sent",
        "stage": "create_container",
        "status_code": response.status_code,
    }
    trace_id = None
    if len(response.content) <= 16_384:
        try:
            body = response.json()
        except ValueError:
            body = None
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict):
            trace_id = error.get("fbtrace_id")
            for key, field in (("code", "provider_code"), ("error_subcode", "provider_subcode")):
                value = error.get(key)
                if type(value) is int and 0 <= value <= 2_147_483_647:
                    details[field] = value
    # Keep support identifiers in the internal receipt, outside the status message.
    diagnostic = ", ".join(f"{key}={value}" for key, value in details.items() if key != "publication_outcome")
    if not isinstance(trace_id, str) or not _TRACE_ID_PATTERN.fullmatch(trace_id):
        trace_id = response.headers.get("X-FB-Trace-ID")
    if isinstance(trace_id, str) and _TRACE_ID_PATTERN.fullmatch(trace_id):
        details["provider_trace_id"] = trace_id
    return ExternalApiError(
        code="EXTERNAL_API_INSTAGRAM_MEDIA_PREPARE_ERROR",
        message=f"Instagram rejected image container creation ({diagnostic})",
        source="instagram",
        retryable=False,
        details=details,
    )


def _instagram_error(exc: httpx.HTTPStatusError, target_channel: str) -> ExternalApiError:
    message = str(exc)
    details: dict[str, object] = {
        "status_code": exc.response.status_code,
        "target_channel": target_channel,
    }
    try:
        body = exc.response.json()
        if isinstance(body, dict):
            details["meta_error"] = body
            err = body.get("error")
            if isinstance(err, dict):
                message = str(err.get("message") or message)
    except Exception:
        pass
    return ExternalApiError(
        code="EXTERNAL_API_INSTAGRAM_HTTP_ERROR",
        message=f"Instagram API error: {message}",
        source="instagram",
        retryable=exc.response.status_code in (408, 409, 425, 429, 500, 502, 503, 504),
        details=details,
    )
