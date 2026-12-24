"""Verify the standalone, provider-specific Reel format layer."""

import hashlib
from pathlib import Path
import subprocess

import pytest

from postbridge.integrations.instagram import reel_format


def _make_mp4(path: Path, *, edit_list: bool = True, audio_offset: str = "0") -> None:
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-v", "error",
            "-f", "lavfi", "-i", "testsrc=size=320x480:rate=30:duration=4.5",
            "-itsoffset", audio_offset, "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=3.8",
            "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
            "-use_editlist", str(int(edit_list)), str(path),
        ],
        check=True, timeout=15,
    )


@pytest.mark.parametrize("needs_derivative", [True, False])
def test_reel_format_keeps_source_and_writes_only_when_needed(tmp_path, needs_derivative):
    original = tmp_path / "source.mp4"
    derivative = tmp_path / "derivative.mp4"
    _make_mp4(original, edit_list=needs_derivative)
    source_digest = hashlib.sha256(original.read_bytes()).digest()

    assert reel_format.prepare_reel_file(original, derivative) is needs_derivative

    assert hashlib.sha256(original.read_bytes()).digest() == source_digest
    assert derivative.exists() is needs_derivative
    if needs_derivative:
        assert not reel_format._needs_remux(derivative)
        reel_format._verify_timing(original, derivative)


def test_reel_format_rejects_timing_shift(tmp_path):
    original = tmp_path / "delayed-audio.mp4"
    _make_mp4(original, audio_offset="0.25")

    with pytest.raises(ValueError, match="content or timing"):
        reel_format.prepare_reel_file(original, tmp_path / "derivative.mp4")
