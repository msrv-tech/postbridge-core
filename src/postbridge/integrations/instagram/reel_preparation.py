"""Prepare one managed article MP4 for Instagram's URL-based Reel publisher."""

import hashlib
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy.orm import Session

from postbridge.domain.models import ManagedPostMedia, PostPayload
from postbridge.infrastructure.media_storage import (
    copy_media_object_to_file,
    managed_media_url,
    open_sized_media_object,
    upload_media_file,
)
from postbridge.integrations.instagram.reel_format import MAX_REEL_BYTES, prepare_reel_file
from postbridge.integrations.media_download import article_media_error, media_urls


def _materialize_reel(key: str, path: Path, *, digest: str, size: int) -> None:
    try:
        stored_digest = hashlib.sha256()
        with open_sized_media_object(key, expected_bytes=size) as chunks:
            for chunk in chunks:
                stored_digest.update(chunk)
    except FileNotFoundError:
        upload_media_file(key, path, "video/mp4")
    else:
        if stored_digest.hexdigest() != digest:
            raise RuntimeError("Managed Reel derivative hash does not match")


def prepare_managed_article_reel(
    session: Session, tenant_id: str, post: PostPayload, *, target_id: str, attempt_id: str,
) -> str | None:
    urls = media_urls(post, limit=2)
    if len(urls) != 1 or not post.article_media:
        return None
    original_url = urls[0]
    source = post.article_media.get(original_url)
    if source is None or source.content_type != "video/mp4":
        return None
    if source.asset_id is None:
        raise article_media_error("instagram", "UNSUPPORTED", "Expected a verified managed Reel asset")
    if not 0 < source.byte_size <= MAX_REEL_BYTES:
        raise article_media_error("instagram", "TOO_LARGE", "The Reel exceeds the provider size limit")
    with TemporaryDirectory(prefix="postbridge-instagram-reel-") as directory:
        original = Path(directory) / "original.mp4"
        derivative = Path(directory) / "reel.mp4"
        try:
            copy_media_object_to_file(source.object_key, original, expected_bytes=source.byte_size)
        except (OSError, RuntimeError, BotoCoreError, ClientError):
            raise article_media_error("instagram", "READ_ERROR", "Could not stage the managed Reel",
                                      retryable=True) from None
        try:
            if not prepare_reel_file(original, derivative):
                return None
            with derivative.open("rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
            size = derivative.stat().st_size
            from postbridge.services.publication_media_lifecycle import reserve_and_store_publication_media

            prepared = reserve_and_store_publication_media(
                session, tenant_id=tenant_id, target_id=target_id, attempt_id=attempt_id,
                source_asset_id=source.asset_id, digest=digest, byte_size=size,
                materialize=lambda key: _materialize_reel(key, derivative, digest=digest, size=size),
            )
            url = managed_media_url(prepared.asset_id, prepared.object_key)
            original_origin, derivative_origin = urlsplit(original_url), urlsplit(url)
            if ((original_origin.scheme, original_origin.netloc) != (derivative_origin.scheme, derivative_origin.netloc)
                    or derivative_origin.scheme not in {"http", "https"} or not derivative_origin.hostname
                    or derivative_origin.username or derivative_origin.password
                    or derivative_origin.query or derivative_origin.fragment):
                raise ValueError("Reel derivative needs a stable URL on the article media origin")
        except (ValueError, KeyError, TypeError, ZeroDivisionError, TimeoutError, subprocess.SubprocessError):
            raise article_media_error("instagram", "REEL_FORMAT_UNSUPPORTED",
                                      "Could not prepare a compatible Reel while preserving its timing") from None
        except (OSError, RuntimeError, BotoCoreError, ClientError):
            raise article_media_error("instagram", "STORE_ERROR", "Could not prepare or store the Reel",
                                      retryable=True) from None
    post.media_url = url
    post.media_urls = None
    post.article_media = {
        url: ManagedPostMedia(prepared.object_key, "video/mp4", prepared.byte_size, asset_id=prepared.asset_id),
    }
    return prepared.asset_id
