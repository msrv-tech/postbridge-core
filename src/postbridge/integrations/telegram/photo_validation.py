"""Strict, bounded decoding of one local Telegram photo candidate."""

import os
from pathlib import Path
from selectors import DefaultSelector, EVENT_READ
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

from postbridge.domain.errors import ValidationError

_DECODER_TIMEOUT_SECONDS = 5


def is_valid_telegram_photo(data: bytes, *, png: bool) -> bool:
    from postbridge.services.video_media import inspect_media

    try:
        with TemporaryDirectory(prefix="postbridge-telegram-photo-") as directory:
            path = Path(directory) / ("photo.png" if png else "photo.jpg")
            path.write_bytes(data)
            metadata = inspect_media(path)
            width, height = metadata["width"], metadata["height"]
            return bool(
                metadata["kind"] == "image"
                and min(width, height) > 0
                and width + height <= 10_000
                and max(width, height) <= 20 * min(width, height)
                and has_decodable_photo_frame(path, png=png)
            )
    except (OSError, RuntimeError, ValidationError):
        return False


def has_decodable_photo_frame(path: Path, *, png: bool) -> bool:
    demuxer, codec = ("png_pipe", "png") if png else ("jpeg_pipe", "mjpeg")
    return _run_photo_decoder([*_photo_decoder_args(path, demuxer, codec), "-f", "null", "-"])


def static_webp_as_png(data: bytes, *, max_bytes: int) -> bytes | None:
    """Make a bounded PNG upload without modifying the managed WebP original."""
    # The VP8X animation flag means a single decoded frame would change the content.
    if len(data) > 20 and data[12:16] == b"VP8X" and data[20] & 0x02:
        return None

    try:
        with TemporaryDirectory(prefix="postbridge-telegram-webp-") as directory:
            source = Path(directory) / "photo.webp"
            output = source.with_suffix(".png")
            source.write_bytes(data)
            command = [
                *_photo_decoder_args(source, "webp_pipe", "webp"),
                "-map_metadata", "-1", "-c:v", "png", "-pix_fmt", "rgba", "-pred", "mixed",
                "-fs", str(max_bytes), "-f", "image2pipe", str(output),
            ]
            if not _run_photo_decoder(command) or not 0 < output.stat().st_size <= max_bytes:
                return None
            return output.read_bytes()
    except OSError:
        return None


def _photo_decoder_args(path: Path, demuxer: str, codec: str) -> list[str]:
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-loglevel", "warning",
        "-xerror", "-abort_on", "empty_output", "-max_alloc", "67108864",
        "-filter_threads", "1", "-protocol_whitelist", "file,pipe",
        "-format_whitelist", demuxer, "-nofind_stream_info", "-f", demuxer,
        "-c:v", codec, "-threads", "1",
        "-max_pixels", "16777216", "-err_detect", "crccheck+bitstream+buffer+explode",
        "-i", str(path), "-map", "0:v:0", "-frames:v", "1", "-threads:v", "1",
    ]


def _run_photo_decoder(command: list[str]) -> bool:
    deadline = monotonic() + _DECODER_TIMEOUT_SECONDS
    with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
        try:
            # The decoder can return success after concealing damage and logging
            # a warning. Reject the first diagnostic without collecting stderr.
            with DefaultSelector() as events:
                events.register(process.stderr, EVENT_READ)
                if not events.select(max(0, deadline - monotonic())):
                    return False
                if os.read(process.stderr.fileno(), 1):
                    return False
            return process.wait(timeout=max(0, deadline - monotonic())) == 0
        except subprocess.TimeoutExpired:
            return False
        finally:
            if process.poll() is None:
                process.kill()
