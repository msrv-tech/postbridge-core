"""Pin the hosted operator's mode once per eligible video occurrence."""

from datetime import UTC, datetime
from hashlib import sha256
import json
from sqlalchemy import select

import httpx

from postbridge.config import get_settings
from postbridge.models.domain import VideoAgentExecutionOrm
from postbridge.services.video_media import video_error
from postbridge.services.video_schedules import utc
from postbridge.services.video_studio import VideoCreate, capabilities


def resolved_video_input(snapshot):
    if decision := snapshot.get("media_generation"):
        return {**snapshot["video"], "generation_profile": decision["generation_profile"]}
    return snapshot["video"]


def _profile(snapshot, mode):
    video = VideoCreate.model_validate(snapshot["video"])
    need_images = (video.mode == "autopilot" and not video.scenes or
                   any(not scene.asset_id or scene.regenerate_image for scene in video.scenes))
    if video.generated_visuals == "video" or any(scene.regenerate_video or not scene.asset_id and scene.generation_kind == "video"
                                                for scene in video.scenes):
        raise video_error("VIDEO_GENERATION_PROFILE_INCOMPATIBLE", "The administrator media mode covers static frames and speech")
    available = capabilities(check_gateway=True)["generation_profiles"]
    template = (video.generation_profile.model_dump(mode="json") if video.generation_profile else {})
    profile = {}
    for stage, needed in (("image", need_images), ("speech", video.narration_enabled or bool(snapshot.get("variants")))):
        if not needed:
            continue
        provider = "google" if mode == "gemini" else "openai"
        candidates = [row for row in available[stage] if row["provider"] == provider]
        if not candidates:
            raise video_error("VIDEO_GENERATION_PROFILE_UNAVAILABLE", f"The administrator's {stage} route is unavailable")
        requested = template.get(stage) or {}
        chosen = next((row for row in candidates if row["model"] == requested.get("model")), candidates[0])
        profile[stage] = {"provider": provider, "model": chosen["model"]}
        if stage == "speech":
            variants = {row["language"]: row["voice"] for row in snapshot.get("variants", ())}
            voices = {}
            for language in {video.language, *variants}:
                supported = chosen["voices_by_language"].get(language, ())
                if not supported:
                    raise video_error("VIDEO_GENERATION_PROFILE_INCOMPATIBLE", "The administrator speech route does not support this language")
                preferred = (requested.get("voices_by_language") or {}).get(language) or variants.get(language, video.voice)
                voices[language] = preferred if preferred in supported else supported[0]
            profile[stage]["voices_by_language"] = voices
    return profile or None


def pin_run_mode(db, execution, lease_token):
    snapshot = execution.input_snapshot
    settings = get_settings()
    if not settings.saas_base_url or not settings.status_event_webhook_token:
        raise video_error("VIDEO_GENERATION_PROFILE_UNAVAILABLE", "The configured administrator media mode is unavailable")
    canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()
    with httpx.Client(timeout=15, follow_redirects=False) as client:
        response = client.post(f"{settings.saas_base_url.rstrip('/')}/internal/video/generation-mode/resolve",
            headers={"X-Core-Event-Token": settings.status_event_webhook_token}, json={
                "tenant_id": execution.tenant_id, "task_id": execution.task_id, "execution_id": execution.id,
                "input_sha256": sha256(canonical).hexdigest(),
            })
    if response.status_code >= 500:
        raise ConnectionError("The administrator video mode could not be resolved")
    if response.status_code != 200:
        raise video_error("VIDEO_GENERATION_PROFILE_UNAVAILABLE", "The video run could not resolve the administrator media mode")
    value = response.json()
    if (not isinstance(value, dict) or value.get("managed") is not True or value.get("mode") not in ("openai", "gemini")
            or type(value.get("revision")) is not int or value["revision"] < 0):
        raise video_error("VIDEO_GENERATION_PROFILE_UNAVAILABLE", "The rollout scope or administrator media mode does not match")
    # Use the same immutable receipt if authorization succeeded before a crash.
    profile = _profile(snapshot, value["mode"])
    locked = db.scalar(select(VideoAgentExecutionOrm).where(VideoAgentExecutionOrm.id == execution.id)
                       .with_for_update().execution_options(populate_existing=True))
    if (not locked or locked.lease_token != lease_token or locked.lease_until is None
            or utc(locked.lease_until) <= datetime.now(UTC) or locked.input_snapshot != snapshot):
        raise InterruptedError("The video preparation lease or snapshot changed")
    locked.input_snapshot = {**snapshot, "media_generation": {"mode": value["mode"], "revision": value["revision"],
                                                            "generation_profile": profile}}
    db.commit()
