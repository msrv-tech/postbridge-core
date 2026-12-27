"""Scheduled outro through admission, montage and preparation for review."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
import math
import shutil
import struct
import subprocess
from uuid import uuid4
import wave

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from postbridge.domain.errors import ValidationError as VideoError
from postbridge.infrastructure.media_storage import upload_media_file
from postbridge.models.domain import (
    AgentRunOrm, ChannelOrm, ContentItemOrm, MediaAssetOrm, PublicationPlanOrm, PublicationTargetOrm,
    VideoAgentExecutionOrm, VideoProductionJobOrm, VideoProjectOrm, VideoSpeechAssetOrm,
)
from postbridge.services import video_autopilot, video_media
from postbridge.services.video_batches import ProjectBatchCreate
from postbridge.services.video_post_drafts import PrepareVideoPost, prepare_post_draft
from postbridge.services.video_schedules import create_video_agent_task, synchronize_video_agent_runs
from postbridge.services.video_studio import VideoCreate, get_project, store_video_material
from postbridge.workers import tasks, video_schedule_tasks, video_tasks
from tests.test_video_studio import state  # noqa: F401


def _ffmpeg(path, *args):
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), *args],
        capture_output=True, check=True, timeout=30,
    ).stdout


def _speech(db, tenant, directory, transcript, frequency):
    identifier = str(uuid4())
    key = f"tenants/{tenant}/media/{identifier}.wav"
    wav = directory / "speech.wav"
    count = 24_000
    with wave.open(str(wav), "wb") as stream:
        stream.setparams((1, 2, 24_000, 0, "NONE", "not compressed"))
        stream.writeframes(b"".join(struct.pack("<h", round(6000 * math.sin(math.tau * frequency * i / 24_000)))
                                    for i in range(count)))
    upload_media_file(key, wav, "audio/wav")
    db.add(MediaAssetOrm(id=identifier, tenant_id=tenant, object_key=key,
                         content_type="audio/wav", byte_size=wav.stat().st_size))
    db.flush()
    db.add(VideoSpeechAssetOrm(asset_id=identifier, tenant_id=tenant, cache_key=sha256(key.encode()).hexdigest(),
                               text_hash=sha256(transcript.encode()).hexdigest(), sample_count=count,
                               alignment_json={"words": [{"text": transcript, "start": 0.1, "end": 0.9}]}))
    db.commit()
    return identifier


@pytest.mark.parametrize(("language", "transcript", "outro", "expected", "frequency"), [
    ("ru", "Свет в мастерской", {"text": "From the workshop", "text_by_language": {"ru": "Из нашей мастерской"}},
     "Из нашей мастерской", 330),
    ("en", "Walk the orchard", {"text": "Field notes / 100% local", "text_by_language": {"ru": "Полевые записи"},
                               "duration_seconds": 1.5},
     "Field notes / 100%\nlocal", 550),
])
def test_scheduled_outro_keeps_main_frames_and_speech(state, monkeypatch, language, transcript, outro, expected, frequency):
    db, tenant, other, material, directory = state
    if language == "en":
        tenant = other
        material = store_video_material(db, tenant, directory / "source.png")
    speech = _speech(db, tenant, directory, transcript, frequency)
    factory = video_tasks.SESSION_LOCAL
    monkeypatch.setattr(tasks, "SESSION_LOCAL", factory)
    monkeypatch.setattr(video_schedule_tasks, "SESSION_LOCAL", factory)
    monkeypatch.setattr(video_autopilot, "gateway_json", lambda *_a, **_kw: pytest.fail("unexpected AI gateway"))
    rendered = []
    render_outro = video_media._render_outro

    def capture(options, settings, segment):
        render_outro(options, settings, segment)
        lines = sorted(segment.parent.glob("outro-line-*.txt"))
        rendered.append((settings["language"], "\n".join(line.read_text(encoding="utf-8") for line in lines)))

    monkeypatch.setattr(video_media, "_render_outro", capture)
    channel = str(uuid4())
    db.add(ChannelOrm(id=channel, tenant_id=tenant, platform="postbridge",
                      kind="source", title="Editorial", external_id="editorial", status="connected"))
    db.commit()

    def render(settings):
        key = str(uuid4())
        goal = f"Scheduled {language} fixture"
        schedule = create_video_agent_task(
            db, tenant_id=tenant, channel_id=channel, goal_text=goal, schedule_cron="0 9 * * *",
            timezone="UTC", created_by="owner", autonomy_mode="draft_approval", max_candidates_per_run=1,
            task_config={"request_key": key, "notify": False, "video": {
                "brief": goal, "request_key": key, "language": language, "brand_name": "Studio",
                "brand_color": "#64a9bd", "outro": settings, "scenes": [{
                    "asset_id": material["media_asset_id"], "duration_seconds": 1.25, "caption": transcript,
                    "narration_text": transcript, "speech_asset_id": speech,
                }],
            }},
        )
        schedule.next_run_at = datetime.now(UTC) - timedelta(minutes=1)
        db.commit()
        assert tasks.process_due_agent_tasks_task.run() == 1
        run = db.scalar(select(AgentRunOrm).where(AgentRunOrm.agent_task_id == schedule.id))
        assert run.trigger_type == "scheduled" and tasks.process_due_agent_tasks_task.run() == 0
        video_schedule_tasks.prepare_video_agent_run.run(run.id)
        video_schedule_tasks.prepare_video_agent_run.run(run.id)
        db.expire_all()
        execution = db.get(VideoAgentExecutionOrm, run.id)
        assert ("outro" in execution.input_snapshot["video"]) == (settings is not None)
        project = get_project(db, tenant, execution.project_id)
        video_tasks.process_video_job.run(project["current"]["job_id"])
        video_tasks.process_video_job.run(project["current"]["job_id"])
        db.expire_all()
        synchronize_video_agent_runs(db)
        db.commit()
        db.refresh(run)
        assert run.status == "awaiting_review"
        current = get_project(db, tenant, project["id"])["current"]
        assert current["status"] == "succeeded", current
        assert current["usage"]["tokens_charged"] == 0
        assert len(current["scenes"]) == 1 and current["scenes"][0]["speech_asset_id"] == speech
        assert current["scenes"][0]["speech_words"][0]["text"] == transcript
        assert current["scenes"][0]["duration_seconds"] == 1.25
        asset = db.get(MediaAssetOrm, current["output_asset_id"])
        return project, current, directory / "storage" / asset.object_key

    legacy, without, main_file = render(None)
    project, with_outro, output = render(outro)
    assert legacy["id"] != project["id"]
    assert "outro" not in without and with_outro["outro"]["text"] == outro["text"]
    assert rendered == [(language, expected)]
    increase = with_outro["output_duration_seconds"] - without["output_duration_seconds"]
    assert increase == pytest.approx(outro.get("duration_seconds", 1.2), abs=0.085)
    assert video_media.inspect_media(output) == {
        "width": 1080, "height": 1920, "duration_seconds": with_outro["output_duration_seconds"],
        "kind": "video", "has_audio": True,
    }

    main_frame = ["-ss", "0.5", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    assert _ffmpeg(main_file, *main_frame) == _ffmpeg(output, *main_frame)
    main_pcm = ["-t", "0.95", "-map", "0:a:0", "-f", "s16le", "-"]
    assert _ffmpeg(main_file, *main_pcm) == _ffmpeg(output, *main_pcm)
    tail_pcm = _ffmpeg(output, "-ss", "1.5", "-map", "0:a:0", "-f", "s16le", "-")
    assert tail_pcm and max(abs(sample) for (sample,) in struct.iter_unpack("<h", tail_pcm)) < 30
    tail_frame = _ffmpeg(output, "-ss", "1.7", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-")
    visible_text = [(index % 1080, index // 1080) for index, value in enumerate(tail_frame) if value > 205]
    assert len(visible_text) > 500 and all(135 < x < 930 and 770 < y < 1150 for x, y in visible_text)

    prepare = PrepareVideoPost(expected_version=1, caption=transcript)
    draft = prepare_post_draft(db, tenant, project["id"], prepare)
    assert prepare_post_draft(db, tenant, project["id"], prepare)["content_item_id"] == draft["content_item_id"]
    assert db.get(ContentItemOrm, draft["content_item_id"]).status == "draft"
    assert db.scalar(select(func.count()).select_from(VideoProjectOrm)) == 2
    assert db.scalar(select(func.count()).select_from(VideoProductionJobOrm)) == 2
    assert db.scalar(select(func.count()).select_from(PublicationPlanOrm)) == 0
    assert db.scalar(select(func.count()).select_from(PublicationTargetOrm)) == 0
    shutil.copyfile(output, directory / f"draft-{language}.mp4")


def test_outro_validation_and_legacy_serialization():
    base = {"brief": "Field notes", "request_key": "test-outro", "mode": "autopilot", "language": "en"}
    assert VideoCreate(**base, outro=None).model_dump() == VideoCreate(**base).model_dump()
    assert "outro" not in VideoCreate(**base).model_dump()
    for bad in [{"duration_seconds": 1.6, "text": "A"}, {"text": "A\nB"}, {"text_by_language": {"ru": "Текст"}},
                {"text_by_language": {"de": "Text"}}, {"text": "x" * 73}]:
        with pytest.raises(ValidationError):
            VideoCreate(**base, outro=bad)
    with pytest.raises(ValidationError, match="Leave room for the outro"):
        VideoCreate(**base, duration_seconds=44, outro={"text": "A", "duration_seconds": 1.5})
    video = VideoCreate(**base, outro={"text_by_language": {"en": "Caption"}})
    with pytest.raises(ValidationError, match="every voice variant language"):
        ProjectBatchCreate(request_key="outro-batch", video=video, variants=[{"language": "ru"}])
    with pytest.raises(VideoError) as caught:
        video_media.check_outro_duration({"outro": {"text": "End"}}, [{"duration_seconds": 44.1}])
    assert caught.value.code == "VIDEO_OUTRO_DURATION_LIMIT"
