"""Verify the standalone, provider-specific Reel format layer."""

import hashlib
from pathlib import Path
import subprocess
from time import monotonic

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


def _make_high_bitrate_aac(
    path: Path, *, rate: int = 48000, channels: int = 1, audio_offset: str = "0",
    video_codec: str = "libx264", edit_list: bool = True,
) -> None:
    encoder_options = ["-x265-params", "pools=none:frame-threads=1:log-level=error", "-tag:v", "hvc1"]
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=480x270:rate=30000/1001:duration=7.1",
            "-itsoffset", audio_offset, "-f", "lavfi", "-i", f"anoisesrc=color=pink:seed=9:r={rate}:d=6.9",
            "-c:v", video_codec, "-threads", "1", "-bf", "2" if edit_list else "0", "-pix_fmt", "yuv420p",
            *(encoder_options if video_codec == "libx265" else ()),
            "-c:a", "aac", "-b:a", "176000", "-ac", str(channels), "-movflags", "+faststart",
            "-use_editlist", str(int(edit_list)), str(path),
        ],
        check=True, timeout=30,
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


@pytest.mark.parametrize(("rate", "channels", "codec", "edit_list"), [
    (48000, 1, "libx264", True),
    (44100, 2, "libx265", True),
    (48000, 2, "libx264", False),
])
def test_reel_normalizes_only_aac_above_the_limit(tmp_path, rate, channels, codec, edit_list):
    source, output = tmp_path / "source.mp4", tmp_path / "derivative.mp4"
    _make_high_bitrate_aac(source, rate=rate, channels=channels, video_codec=codec, edit_list=edit_list)
    original_bytes = source.read_bytes()
    deadline = monotonic() + 30
    before = reel_format._validate_reel(source, deadline)
    assert before.bit_rate > 128_000
    assert reel_format._needs_remux(source) is edit_list

    assert reel_format.prepare_reel_file(source, output)

    after = reel_format._validate_reel(output, deadline)
    assert (after.sample_rate, after.channels) == (rate, channels)
    assert 0 < after.bit_rate <= 128_000
    assert source.read_bytes() == original_bytes
    assert not reel_format._needs_remux(output)
    reel_format._verify_timing(source, output, video_only=True, deadline=deadline)
    reel_format._verify_normalized_audio(source, output, before, after, deadline)
    assert not reel_format.prepare_reel_file(output, tmp_path / "no-second-derivative.mp4")


@pytest.mark.parametrize("offset", ["0.083", "0.160"])
def test_reel_rejects_aac_normalization_that_would_remove_audio_delay(tmp_path, offset):
    source = tmp_path / "offset.mp4"
    _make_high_bitrate_aac(source, channels=2, audio_offset=offset)

    with pytest.raises(ValueError, match="change the audio timing"):
        reel_format.prepare_reel_file(source, tmp_path / "output.mp4")


def test_reel_checks_measured_output_rate_and_keeps_source(tmp_path, monkeypatch):
    source = tmp_path / "source.mp4"
    _make_high_bitrate_aac(source, channels=2)
    contents = source.read_bytes()
    monkeypatch.setattr(reel_format, "_AAC_TARGET_BIT_RATE", 176_000)

    with pytest.raises(ValueError, match="AAC bitrate exceeds"):
        reel_format.prepare_reel_file(source, tmp_path / "output.mp4")

    assert source.read_bytes() == contents


def test_reel_rejects_high_rate_audio_without_resampling(tmp_path):
    source = tmp_path / "high-sample-rate.mp4"
    _make_high_bitrate_aac(source, rate=96000)

    with pytest.raises(ValueError, match="Audio falls outside"):
        reel_format.prepare_reel_file(source, tmp_path / "output.mp4")


def test_reel_rejects_file_over_size_limit_before_probing(tmp_path, monkeypatch):
    source = tmp_path / "too-large.mp4"
    with source.open("wb") as file:
        file.truncate(300_000_001)
    monkeypatch.setattr(reel_format, "_probe", lambda *args, **kwargs: pytest.fail("Oversize input reached ffprobe"))

    with pytest.raises(ValueError, match="size limit"):
        reel_format.prepare_reel_file(source, tmp_path / "output.mp4")
