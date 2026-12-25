"""Download media URLs before platform-specific uploads."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from pathlib import PurePosixPath
from urllib.parse import urlparse

import httpx
from botocore.exceptions import BotoCoreError, ClientError

from postbridge.domain.errors import ExternalApiError
from postbridge.domain.models import PostPayload
from postbridge.infrastructure.media_storage import read_media_object

_ARTICLE_MEDIA_EXTENSIONS = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "video/mp4": ".mp4",
}


@dataclass(frozen=True, slots=True)
class DownloadedMedia:
    url: str
    data: bytes
    content_type: str
    filename: str


def media_urls(payload: PostPayload, *, limit: int) -> list[str]:
    urls: list[str] = []
    if payload.media_url:
        urls.append(payload.media_url)
    if payload.media_urls:
        urls.extend(payload.media_urls)
    out: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        value = (raw or "").strip()
        if value and value not in seen:
            out.append(value)
            seen.add(value)
        if len(out) >= limit:
            break
    return out


def filename_from_url(url: str) -> str:
    name = PurePosixPath(urlparse(url).path).name.strip()
    return name or "postbridge-media"


def article_media_type(payload: PostPayload, url: str, *, source: str, allow_webp: bool = False) -> str:
    asset = (payload.article_media or {}).get(url)
    content_type = asset.content_type if asset else ""
    if content_type == "image/jpg":
        content_type = "image/jpeg"
    if content_type not in _ARTICLE_MEDIA_EXTENSIONS or (content_type == "image/webp" and not allow_webp):
        raise article_media_error(source, "UNSUPPORTED", "Expected a managed JPEG, PNG or MP4 attachment")
    return content_type


def article_media_error(source: str, suffix: str, message: str, *, retryable: bool = False) -> ExternalApiError:
    return ExternalApiError(code=f"EXTERNAL_API_{source.upper()}_MEDIA_{suffix}", message=message, source=source,
                            retryable=retryable, details={"publication_outcome": "not_sent"})


def read_article_media(
    payload: PostPayload, url: str, *, source: str, max_bytes: int, allow_webp: bool = False,
) -> DownloadedMedia:
    content_type = article_media_type(payload, url, source=source, allow_webp=allow_webp)
    asset = payload.article_media[url]
    if not 0 < asset.byte_size <= max_bytes:
        raise article_media_error(source, "TOO_LARGE", "The attachment exceeds the provider size limit")
    try:
        data = read_media_object(asset.object_key, max_bytes=asset.byte_size)
    except (OSError, RuntimeError, BotoCoreError, ClientError) as exc:
        raise article_media_error(source, "READ_ERROR", "Could not read the managed attachment", retryable=True) from exc
    valid = {
        "image/jpeg": lambda: data.startswith(b"\xff\xd8\xff"),
        "image/png": lambda: data.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/webp": lambda: (
            len(data) >= 20 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
            and int.from_bytes(data[4:8], "little") == len(data) - 8
        ),
        "video/mp4": lambda: len(data) >= 16 and data[4:8] == b"ftyp" and 16 <= int.from_bytes(data[:4]) <= len(data),
    }
    if (len(data) != asset.byte_size or not valid[content_type]()
            or asset.approved_sha256 is not None and sha256(data).hexdigest() != asset.approved_sha256):
        raise article_media_error(source, "INVALID", "The attachment bytes do not match its stored type and size")
    return DownloadedMedia(url, data, content_type, "postbridge-media" + _ARTICLE_MEDIA_EXTENSIONS[content_type])


def download_media(
    client: httpx.Client,
    url: str,
    *,
    source: str,
    target_channel: str,
    max_bytes: int,
) -> DownloadedMedia:
    try:
        response = client.get(url, follow_redirects=True, timeout=90.0)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise ExternalApiError(
            code=f"EXTERNAL_API_{source.upper()}_MEDIA_DOWNLOAD_ERROR",
            message=f"Could not download media for {source}: HTTP {exc.response.status_code}",
            source=source,
            retryable=exc.response.status_code in (408, 429, 500, 502, 503, 504),
            details={"target_channel": target_channel, "media_url": url[:500]},
        ) from exc
    except httpx.RequestError as exc:
        raise ExternalApiError(
            code=f"EXTERNAL_API_{source.upper()}_MEDIA_DOWNLOAD_ERROR",
            message=f"Network error while downloading media for {source}.",
            source=source,
            retryable=True,
            details={"target_channel": target_channel, "media_url": url[:500]},
        ) from exc
    if len(response.content) > max_bytes:
        raise ExternalApiError(
            code=f"EXTERNAL_API_{source.upper()}_MEDIA_TOO_LARGE",
            message=f"Media file is too large for {source}.",
            source=source,
            retryable=False,
            details={"target_channel": target_channel, "media_url": url[:500]},
        )
    return DownloadedMedia(
        url=url,
        data=response.content,
        content_type=response.headers.get("content-type", "application/octet-stream"),
        filename=filename_from_url(url),
    )
