"""Publisher for Bluesky posts through AT Protocol XRPC."""

from __future__ import annotations

import time
from urllib.parse import urlparse
from datetime import UTC, datetime

import httpx

from postbridge.api.schemas import BlueskyCredentials
from postbridge.config import Settings, get_settings
from postbridge.domain.errors import ConfigurationError, ExternalApiError
from postbridge.domain.models import PostPayload
from postbridge.integrations.bluesky.richtext import link_facets
from postbridge.integrations.bluesky.rule_post_text import BLUESKY_TEXT_LIMIT
from postbridge.integrations.media_download import (
    article_media_error, article_media_type, download_media, media_urls, read_article_media,
)

BLUESKY_DEFAULT_SERVICE = "https://bsky.social"
BLUESKY_MAX_IMAGE_BYTES = 1_000_000
BLUESKY_MAX_IMAGES = 4


def _trim_text(text: str) -> str:
    value = (text or "").strip() or " "
    if len(value) <= BLUESKY_TEXT_LIMIT:
        return value
    return value[: BLUESKY_TEXT_LIMIT - 1].rstrip() + "..."


class BlueskyPublisher:
    """Client for publishing text posts to Bluesky."""

    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()

    def publish_post(
        self,
        target_channel: str,
        payload: PostPayload,
        credentials: BlueskyCredentials | None = None,
    ) -> str | None:
        creds = credentials or self._credentials_from_env()
        if not creds.identifier or not creds.app_password:
            raise ConfigurationError("Missing Bluesky identifier or app password.")
        service_url = (creds.service_url or self.settings.bluesky_service_url).rstrip("/")
        dispatching = False
        try:
            with httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0)) as client:
                session = client.post(
                    f"{service_url}/xrpc/com.atproto.server.createSession",
                    json={"identifier": creds.identifier, "password": creds.app_password},
                )
                session.raise_for_status()
                session_data = session.json()
                access_jwt = session_data.get("accessJwt")
                did = session_data.get("did")
                if not access_jwt or not did:
                    raise ExternalApiError(
                        code="EXTERNAL_API_BLUESKY_AUTH_ERROR",
                        message="Bluesky session response did not include accessJwt and did.",
                        source="bluesky",
                        retryable=False,
                        details={"target_channel": target_channel},
                    )
                record: dict[str, object] = {
                    "$type": "app.bsky.feed.post",
                    "text": _trim_text(payload.text),
                    "createdAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                }
                facets = link_facets(str(record["text"]), source_text=(payload.text or "").strip() or " ")
                if facets:
                    record["facets"] = facets
                urls = media_urls(payload, limit=BLUESKY_MAX_IMAGES + 1)
                types = ([article_media_type(payload, url, source="bluesky") for url in urls]
                         if payload.article_media is not None else [])
                if "video/mp4" in types:
                    if len(urls) != 1:
                        raise article_media_error("bluesky", "UNSUPPORTED", "Send one MP4 without additional attachments")
                    video = self._upload_article_video(client, service_url, session_data, payload, urls[0])
                    record["embed"] = {"$type": "app.bsky.embed.video", "video": video}
                else:
                    if payload.article_media is not None and len(urls) > BLUESKY_MAX_IMAGES:
                        raise article_media_error("bluesky", "UNSUPPORTED", "Bluesky supports up to four images")
                    images = self._upload_images(client=client, service_url=service_url, access_jwt=access_jwt,
                                                 payload=payload, target_channel=target_channel)
                    if images:
                        record["embed"] = {"$type": "app.bsky.embed.images", "images": images}
                dispatching = True
                response = client.post(
                    f"{service_url}/xrpc/com.atproto.repo.createRecord",
                    headers={"Authorization": f"Bearer {access_jwt}"},
                    json={
                        "repo": did,
                        "collection": "app.bsky.feed.post",
                        "record": record,
                    },
                )
                response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if payload.article_media is not None and not dispatching:
                status = exc.response.status_code
                if status in {401, 403}:
                    raise article_media_error("bluesky", "PERMISSION_REQUIRED",
                                              "Bluesky refused the credentials or the media upload") from exc
                raise article_media_error("bluesky", "UPLOAD_ERROR", f"Bluesky media preparation failed (HTTP {status})",
                                          retryable=status == 429 or status >= 500) from exc
            raise _bluesky_error(exc, target_channel) from exc
        except httpx.RequestError as exc:
            if payload.article_media is not None and not dispatching:
                raise article_media_error("bluesky", "UPLOAD_ERROR", "Could not prepare Bluesky media", retryable=True) from exc
            raise ExternalApiError(
                code="EXTERNAL_API_BLUESKY_REQUEST_ERROR",
                message="Bluesky API transport error",
                source="bluesky",
                retryable=True,
                details={"target_channel": target_channel},
            ) from exc
        data_obj = response.json()
        uri = data_obj.get("uri") if isinstance(data_obj, dict) else None
        return str(uri) if uri is not None else None

    def _credentials_from_env(self) -> BlueskyCredentials:
        return BlueskyCredentials(
            identifier=self.settings.bluesky_identifier or "",
            app_password=self.settings.bluesky_app_password or "",
            service_url=self.settings.bluesky_service_url,
        )

    def _upload_images(
        self,
        *,
        client: httpx.Client,
        service_url: str,
        access_jwt: str,
        payload: PostPayload,
        target_channel: str,
    ) -> list[dict[str, object]]:
        images: list[dict[str, object]] = []
        for url in media_urls(payload, limit=BLUESKY_MAX_IMAGES):
            if payload.article_media is not None:
                media = read_article_media(payload, url, source="bluesky", max_bytes=BLUESKY_MAX_IMAGE_BYTES)
            else:
                media = download_media(client, url, source="bluesky", target_channel=target_channel,
                                       max_bytes=BLUESKY_MAX_IMAGE_BYTES)
            if not media.content_type.lower().split(";", 1)[0].startswith("image/"):
                raise ExternalApiError(
                    code="EXTERNAL_API_BLUESKY_MEDIA_TYPE_UNSUPPORTED",
                    message="Bluesky publishing supports image media uploads.",
                    source="bluesky",
                    retryable=False,
                    details={"target_channel": target_channel, "media_url": url[:500]},
                )
            response = client.post(
                f"{service_url}/xrpc/com.atproto.repo.uploadBlob",
                headers={
                    "Authorization": f"Bearer {access_jwt}",
                    "Content-Type": media.content_type,
                },
                content=media.data,
            )
            response.raise_for_status()
            data_obj = response.json()
            blob = data_obj.get("blob") if isinstance(data_obj, dict) else None
            if blob is not None:
                images.append({"alt": "", "image": blob})
            elif payload.article_media is not None:
                raise article_media_error("bluesky", "UPLOAD_ERROR", "Bluesky did not acknowledge the image blob")
        return images

    def _upload_article_video(self, client, service_url, session, payload, url):
        source = "bluesky"
        media = read_article_media(payload, url, source=source, max_bytes=50_000_000)
        did = session["did"]
        document = session.get("didDoc")
        # A session gateway may differ from the account's PDS. The DID document
        # identifies the token audience only; no request is sent to its URLs.
        services = document.get("service", []) if isinstance(document, dict) and document.get("id") == did else []
        pds = next((item.get("serviceEndpoint") for item in services if isinstance(item, dict)
                    and item.get("id") in {"#atproto_pds", f"{did}#atproto_pds"}
                    and item.get("type") == "AtprotoPersonalDataServer"), None)
        endpoint = urlparse(pds if isinstance(pds, str) else "")
        if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.netloc != endpoint.hostname
                or endpoint.path not in {"", "/"} or endpoint.query or endpoint.fragment):
            raise article_media_error(source, "VIDEO_PDS_REQUIRED", "Bluesky did not identify the account's HTTPS PDS")

        def service_auth(audience, method):
            response = client.get(f"{service_url}/xrpc/com.atproto.server.getServiceAuth",
                                  headers={"Authorization": f"Bearer {session['accessJwt']}"},
                                  params={"aud": audience, "lxm": method, "exp": int(time.time()) + 600}, timeout=8.0)
            response.raise_for_status()
            body = response.json()
            token = body.get("token") if isinstance(body, dict) else None
            if not isinstance(token, str) or not token:
                raise article_media_error(source, "PERMISSION_REQUIRED", "Bluesky did not grant video service authorization")
            return token

        upload_token = service_auth(f"did:web:{endpoint.hostname}", "com.atproto.repo.uploadBlob")
        video_service = "https://video.bsky.app/xrpc"
        response = client.post(f"{video_service}/app.bsky.video.uploadVideo", params={"did": did, "name": media.filename},
                               headers={"Authorization": f"Bearer {upload_token}", "Content-Type": media.content_type},
                               content=media.data)
        response.raise_for_status()
        job = response.json().get("jobStatus", {})
        job_id = job.get("jobId")
        if not isinstance(job_id, str) or not job_id:
            raise article_media_error(source, "UPLOAD_ERROR", "Bluesky did not return a video job")
        status_token = None
        for attempt in range(7):
            if job.get("did") != did or job.get("jobId") != job_id:
                raise article_media_error(source, "UPLOAD_ERROR", "Bluesky returned a different video job")
            if job.get("state") == "JOB_STATE_COMPLETED":
                blob = job.get("blob")
                if isinstance(blob, dict) and blob.get("mimeType") == "video/mp4" and blob.get("ref"):
                    return blob
                break
            if job.get("state") == "JOB_STATE_FAILED" or attempt == 6:
                break
            if status_token is None:
                status_token = service_auth("did:web:video.bsky.app", "app.bsky.video.getJobStatus")
            time.sleep(2)
            response = client.get(f"{video_service}/app.bsky.video.getJobStatus", params={"jobId": job_id},
                                  headers={"Authorization": f"Bearer {status_token}"}, timeout=5.0)
            response.raise_for_status()
            job = response.json().get("jobStatus", {})
        raise article_media_error(source, "VIDEO_NOT_READY", "Bluesky did not return a ready video blob")


def _bluesky_error(exc: httpx.HTTPStatusError, target_channel: str) -> ExternalApiError:
    message = str(exc)
    details: dict[str, object] = {
        "status_code": exc.response.status_code,
        "target_channel": target_channel,
    }
    try:
        body = exc.response.json()
        if isinstance(body, dict):
            details["bluesky_error"] = body
            message = str(body.get("message") or body.get("error") or message)
    except Exception:
        pass
    return ExternalApiError(
        code="EXTERNAL_API_BLUESKY_HTTP_ERROR",
        message=f"Bluesky API error: {message}",
        source="bluesky",
        retryable=exc.response.status_code in (408, 409, 425, 429, 500, 502, 503, 504),
        details=details,
    )
