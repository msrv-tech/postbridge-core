"""Make a staged MP4 compatible with Instagram Reel URL delivery."""

from contextlib import ExitStack, closing
from dataclasses import dataclass
from fractions import Fraction
from itertools import groupby
import json
import os
from pathlib import Path
import re
from selectors import DefaultSelector, EVENT_READ
import struct
import subprocess
from tempfile import TemporaryFile
from time import monotonic

MAX_REEL_BYTES = 300_000_000
_MAX_AAC_BIT_RATE = 128_000
# The native AAC encoder targets an average. Verify the actual rate after encoding.
_AAC_TARGET_BIT_RATE = 120_000
_AAC_PRIMING_SAMPLES = 1024
_PACKET_OUTPUT_LIMIT = 64 * 1024 * 1024
_PROBE_INPUT = ("-protocol_whitelist", "file,pipe", "-format_whitelist", "mov")
_PACKET_FIELD = re.compile(rb'packets\.packet\.(\d+)\.(stream_index|pts_time|duration_time|data_hash)=(.+)')


@dataclass(frozen=True)
class _AudioTrack:
    sample_rate: int
    channels: int
    bit_rate: int
    time_base: Fraction


def _boxes(handle, start, end):
    while start < end:
        handle.seek(start)
        if end - start < 8:
            raise ValueError("Truncated MP4 box")
        size, kind = struct.unpack(">I4s", handle.read(8))
        header_size = 8
        if size == 1:
            if end - start < 16:
                raise ValueError("Truncated MP4 extended box")
            size, = struct.unpack(">Q", handle.read(8))
            header_size = 16
        if size == 0:
            size = end - start
        if not header_size <= size <= end - start:
            raise ValueError("Invalid MP4 box size")
        yield kind, start + header_size, start + size
        start += size


def _needs_remux(path: Path) -> bool:
    with path.open("rb") as handle:
        signature = handle.read(8)
        if (len(signature) != 8 or signature[4:] != b"ftyp"
                or not 16 <= int.from_bytes(signature[:4]) <= path.stat().st_size):
            raise ValueError("The attachment does not have a managed MP4 signature")
        top = {}
        for kind, start, end in _boxes(handle, 0, path.stat().st_size):
            if kind in (b"ftyp", b"moov", b"mdat"):
                top.setdefault(kind, (start, end))
        if set(top) != {b"ftyp", b"moov", b"mdat"}:
            raise ValueError("Incomplete MP4")
        if top[b"moov"][0] > top[b"mdat"][0]:
            return True
        for kind, track_start, track_end in _boxes(handle, *top[b"moov"]):
            if kind != b"trak":
                continue
            for kind, edit_start, edit_end in _boxes(handle, track_start, track_end):
                if kind == b"edts" and any(kind == b"elst" for kind, *_ in _boxes(handle, edit_start, edit_end)):
                    return True
    return False


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("Reel preparation exceeded its time budget")
    return remaining


def _probe(path: Path, *fields: str, deadline: float) -> dict:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-max_alloc", "67108864", *_PROBE_INPUT, *fields, "-of", "json", str(path)],
        check=True, capture_output=True, timeout=min(30, _remaining(deadline)),
    )
    return json.loads(result.stdout)


def _validate_reel(path: Path, deadline: float) -> _AudioTrack | None:
    if not 0 < path.stat().st_size <= MAX_REEL_BYTES:
        raise ValueError("Reel exceeds the MP4 size limit")
    media = _probe(path, "-show_entries",
                   "format=duration:stream=codec_type,codec_name,width,height,field_order,avg_frame_rate,"
                   "sample_rate,channels,bit_rate,time_base", deadline=deadline)
    streams = media["streams"]
    video = [s for s in streams if s["codec_type"] == "video"]
    audio = [s for s in streams if s["codec_type"] == "audio"]
    if len(video) != 1 or len(audio) > 1 or len(streams) != 1 + len(audio):
        raise ValueError("Expected one video track and at most one audio track")
    picture = video[0]
    width, height = picture["width"], picture["height"]
    if (picture["codec_name"] not in {"h264", "hevc"} or picture.get("field_order") != "progressive"
            or not 0 < width <= 1920 or not 0 < height or not 0.01 <= width / height <= 10
            or not 23 <= Fraction(picture["avg_frame_rate"]) <= 60
            or int(picture.get("bit_rate", 0)) > 25_000_000
            or not 3 <= float(media["format"]["duration"]) <= 900):
        raise ValueError("Video falls outside the Reel format requirements")
    if not audio:
        return None
    sound = audio[0]
    track = _AudioTrack(int(sound["sample_rate"]), sound["channels"],
                        int(sound.get("bit_rate", 0)), Fraction(sound["time_base"]))
    if (sound["codec_name"] != "aac" or not 0 < track.sample_rate <= 48_000
            or track.channels not in {1, 2} or track.bit_rate <= 0 or track.time_base <= 0):
        raise ValueError("Audio falls outside the Reel format requirements")
    return track


def _probe_lines(path: Path, deadline: float, *options: str):
    command = [
        "ffprobe", "-v", "error", "-threads", "1", "-max_alloc", "67108864",
        *_PROBE_INPUT, *options, str(path),
    ]
    deadline = min(deadline, monotonic() + 30)
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child, DefaultSelector() as io:
        fd = child.stdout.fileno()
        io.register(fd, EVENT_READ)
        pending = b""
        size = 0
        try:
            while True:
                if not io.select(_remaining(deadline)):
                    raise TimeoutError("Reel timeline inspection timed out")
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > _PACKET_OUTPUT_LIMIT:
                    raise ValueError("MP4 timeline witness exceeds its budget")
                *lines, pending = (pending + chunk).split(b"\n")
                if len(pending) > 4096:
                    raise ValueError("Invalid timeline witness line")
                yield from lines
            if pending or child.wait(timeout=_remaining(deadline)) != 0:
                raise ValueError("Incomplete MP4 timeline witness")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()


def _packets(path: Path, deadline: float, *, video_only: bool):
    selection = ("-select_streams", "v:0") if video_only else ()
    lines = _probe_lines(
        path, deadline, *selection, "-show_packets", "-show_data_hash", "sha256", "-show_entries",
        "packet=stream_index,pts_time,duration_time,data_hash", "-of", "flat",
    )
    try:
        fields = (match.groups() for line in lines if (match := _PACKET_FIELD.fullmatch(line)))
        for _, group in groupby(fields, key=lambda match: match[0]):
            packet = {field: value.strip(b'"') for _, field, value in group}
            values = b" ".join(packet[name] for name in (b"pts_time", b"duration_time", b"data_hash"))
            yield int(packet[b"stream_index"]), values
    finally:
        lines.close()


def _track_rates(path: Path, deadline: float) -> dict:
    metadata = _probe(path, "-show_entries", "stream=index,codec_type,sample_rate", deadline=deadline)
    return {s["index"]: (s["codec_type"], int(s.get("sample_rate", 0))) for s in metadata["streams"]}


def _verify_timing(
    source: Path, output: Path, *, deadline: float | None = None, video_only: bool = False,
) -> None:
    deadline = deadline if deadline is not None else monotonic() + 75
    rates = _track_rates(source, deadline)
    if rates != _track_rates(output, deadline):
        raise ValueError("Reel remux changed the tracks")
    if video_only:
        rates = {index: info for index, info in rates.items() if info[0] == "video"}
    # Remuxing can change cross-track interleaving. Keep a small disk witness per track.
    with ExitStack() as stack:
        witnesses = {index: stack.enter_context(TemporaryFile(dir=source.parent)) for index in rates}
        original_packets = _packets(source, deadline, video_only=video_only)
        stack.callback(original_packets.close)
        for index, values in original_packets:
            witnesses[index].write(values + b"\n")
        for witness in witnesses.values():
            if not witness.tell():
                raise ValueError("Reel track has no packets")
            witness.seek(0)
        rewritten_packets = _packets(output, deadline, video_only=video_only)
        stack.callback(rewritten_packets.close)
        for index, values in rewritten_packets:
            pts, duration, digest = values.split()
            old_pts, old_duration, old_digest = witnesses[index].readline().split()
            _, rate = rates[index]
            # AAC priming/padding can move presentation by at most one packet.
            tolerance = _AAC_PRIMING_SAMPLES / rate + 0.000002 if rate else 0.0001
            if (old_digest != digest or abs(float(old_pts) - float(pts)) > tolerance
                    or abs(float(old_duration) - float(duration)) > tolerance):
                raise ValueError("Reel remux would change the content or timing")
        if any(witness.read(1) for witness in witnesses.values()):
            raise ValueError("Reel remux removed packets")


def _decoded_audio_span(path: Path, track: _AudioTrack, deadline: float) -> tuple[Fraction, Fraction]:
    # Decoded frame timestamps account for the original container's skip-sample metadata.
    frames = _probe_lines(
        path, deadline, "-select_streams", "a:0", "-show_frames", "-show_entries",
        "frame=best_effort_timestamp,nb_samples", "-of", "csv=p=0",
    )
    samples_per_tick = track.time_base * track.sample_rate
    start = end = None
    with closing(frames):
        for frame in frames:
            pts, samples = map(int, frame.split(b","))
            position = pts * samples_per_tick
            if start is None:
                start = end = position
            if samples <= 0 or abs(position - end) > 1:
                raise ValueError("Reel audio has an invalid or discontinuous timeline")
            end += samples
    if start is None:
        raise ValueError("Reel audio contains no decoded frames")
    return start, end


def _verify_normalized_audio(
    source: Path, output: Path, original: _AudioTrack, rewritten: _AudioTrack | None, deadline: float,
) -> None:
    if rewritten is None or (original.sample_rate, original.channels) != (rewritten.sample_rate, rewritten.channels):
        raise ValueError("Reel AAC normalization changed the audio track")
    start, end = _decoded_audio_span(source, original, deadline)
    new_start, new_end = _decoded_audio_span(output, rewritten, deadline)
    # Keep both the decoded span and the signal behind the exposed AAC priming in sync.
    tolerance = _AAC_PRIMING_SAMPLES + 1
    if (abs(start - new_start) > tolerance or abs(start - (new_start + _AAC_PRIMING_SAMPLES)) > tolerance
            or abs(end - new_end) > tolerance or abs((end - start) - (new_end - new_start)) > tolerance):
        raise ValueError("Reel AAC normalization would change the audio timing")


def prepare_reel_file(source: Path, output: Path) -> bool:
    """Write a verified derivative, or return False when the source is compatible."""
    if source.resolve() == output.resolve():
        raise ValueError("The Reel derivative must use a separate path")
    deadline = monotonic() + 120
    audio = _validate_reel(source, deadline)
    normalize_audio = audio is not None and audio.bit_rate > _MAX_AAC_BIT_RATE
    remux_layout = _needs_remux(source)
    if not remux_layout and not normalize_audio:
        return False
    decode_options = ("-err_detect", "explode") if normalize_audio else ()
    audio_options = ("-c:a", "aac", "-b:a", str(_AAC_TARGET_BIT_RATE), "-threads:a", "1") if normalize_audio else ()
    # Keep an already compatible track's positive composition offsets when only changing AAC.
    layout_options = ("-movflags", "+faststart+negative_cts_offsets") if remux_layout else (
        "-movflags", "+faststart", "-avoid_negative_ts", "disabled",
    )
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-max_alloc", "67108864",
         "-threads", "1", *decode_options, *_PROBE_INPUT, "-i", str(source), "-map", "0", "-c", "copy",
         *audio_options, *layout_options, "-use_editlist", "0", "-fs", str(MAX_REEL_BYTES), str(output)],
        check=True, capture_output=True, timeout=min(60, _remaining(deadline)),
    )
    output_audio = _validate_reel(output, deadline)
    if output_audio is not None and output_audio.bit_rate > _MAX_AAC_BIT_RATE:
        raise ValueError("Reel output AAC bitrate exceeds the provider limit")
    if _needs_remux(output):
        raise ValueError("Reel remux did not produce the required MP4 layout")
    _verify_timing(source, output, deadline=deadline, video_only=normalize_audio)
    if audio is not None and normalize_audio:
        _verify_normalized_audio(source, output, audio, output_audio, deadline)
    return True
