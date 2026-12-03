"""Prepare a managed JPEG for a single-photo Instagram feed post."""

from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy.orm import Session

from postbridge.domain.errors import ValidationError
from postbridge.domain.models import ManagedPostMedia, PostPayload
from postbridge.integrations.media_download import article_media_error, media_urls, read_article_media
from postbridge.models.domain import MediaAssetOrm
from postbridge.services.media_assets import store_media_asset
from postbridge.services.video_media import inspect_media

_MAX_JPEG_BYTES = 8_000_000
_MAX_MANAGED_IMAGE_BYTES = 10 * 1024 * 1024


def _feed_ratio_supported(width: int, height: int) -> bool:
    # Meta accepts 4:5 through 1.91:1, inclusive.
    return 4 * height <= 5 * width and 100 * width <= 191 * height


def _prepare_jpeg(data: bytes) -> bytes | None:
    with TemporaryDirectory(prefix="postbridge-instagram-photo-") as directory:
        source = Path(directory) / "source.jpg"
        derivative = Path(directory) / "feed.jpg"
        source.write_bytes(data)
        metadata = inspect_media(source)
        if metadata["kind"] != "image":
            raise ValueError("Expected one JPEG frame")
        if len(data) <= _MAX_JPEG_BYTES and _feed_ratio_supported(metadata["width"], metadata["height"]):
            return None

        # Bound the canvas, then center the whole frame with the minimum padding
        # that satisfies the feed limits. Full chroma resolution keeps odd sizes.
        filters = (
            "scale=w='min(iw,1440)':h='min(ih,1800)':force_original_aspect_ratio=decrease,"
            "format=yuvj444p,"
            "pad=w='max(iw,ceil(4*ih/5))':h='max(ih,ceil(100*iw/191))':"
            "x='(ow-iw)/2':y='(oh-ih)/2':color=black,setsar=1"
        )
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-max_alloc", "67108864",
             "-filter_threads", "1", "-protocol_whitelist", "file,pipe", "-format_whitelist", "jpeg_pipe",
             "-f", "jpeg_pipe", "-threads", "1", "-max_pixels", "16777216", "-i", str(source),
             "-map", "0:v:0", "-map_metadata", "-1", "-vf", filters, "-frames:v", "1",
             "-c:v", "mjpeg", "-threads:v", "1", "-q:v", "3", "-f", "image2", str(derivative)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=15,
        )
        result = inspect_media(derivative)
        if result["kind"] != "image" or not _feed_ratio_supported(result["width"], result["height"]):
            raise ValueError("Prepared image is outside Instagram's feed aspect ratio")
        with derivative.open("rb") as photo:
            prepared = photo.read(_MAX_JPEG_BYTES + 1)
        if len(prepared) > _MAX_JPEG_BYTES:
            raise ValueError("Prepared JPEG exceeds Instagram's size limit")
        return prepared


def prepare_managed_feed_photo(session: Session, tenant_id: str, post: PostPayload) -> None:
    urls = media_urls(post, limit=2)
    if len(urls) != 1 or not post.article_media:
        return
    url = urls[0]
    original = post.article_media.get(url)
    if original is None or original.content_type not in {"image/jpeg", "image/jpg"}:
        return
    media = read_article_media(post, url, source="instagram", max_bytes=_MAX_MANAGED_IMAGE_BYTES)
    try:
        prepared = _prepare_jpeg(media.data)
    except (OSError, ValueError, ValidationError, subprocess.SubprocessError):
        raise article_media_error("instagram", "PREPARE_ERROR", "Could not prepare the managed Instagram JPEG") from None
    if prepared is None:
        return
    try:
        # The dispatch checkpoint commits this row before Instagram can fetch it.
        stored = store_media_asset(session, tenant_id=tenant_id, data=prepared, content_type="image/jpeg",
                                   deduplicate=True, commit=False)
    except (OSError, BotoCoreError, ClientError):
        raise article_media_error("instagram", "PREPARE_ERROR", "Could not store the prepared Instagram JPEG",
                                  retryable=True) from None
    asset = session.get(MediaAssetOrm, stored["media_asset_id"])
    post.media_url = stored["url"]
    post.media_urls = None
    post.article_media = {stored["url"]: ManagedPostMedia(asset.object_key, asset.content_type, asset.byte_size)}
