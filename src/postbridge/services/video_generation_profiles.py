"""Profile shape and admission for the video worker's funded media routes."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from postbridge.integrations.gitsell import openai_media
from postbridge.integrations.gitsell.image_generation import is_gitsell_image_gateway
from postbridge.services.video_media import video_error


Language = Literal["ru", "en"]
ModelId = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9._:-]+$")]
VoiceId = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")]
GOOGLE_IMAGE = "gemini-2.5-flash-image"
GOOGLE_SPEECH = "gemini-2.5-flash-tts"
GOOGLE_VOICES = ("Kore", "Charon", "Puck")


class ImageProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Literal["google", "openai"]
    model: ModelId


class SpeechProfile(ImageProfile):
    voices_by_language: dict[Language, VoiceId] = Field(min_length=1)


class GenerationProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image: ImageProfile | None = Field(default=None, exclude_if=lambda value: value is None)
    speech: SpeechProfile | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def require_selection(self):
        if self.image is None and self.speech is None:
            raise ValueError("Choose at least one generation stage")
        return self


def generation_profiles(settings, *, image_enabled, speech_enabled, funded, check_gateway):
    trusted = (settings.video_studio_enabled and settings.ai_gateway_api_key
               and is_gitsell_image_gateway(settings.ai_gateway_base_url))
    profiles = {
        "image": [{"provider": "google", "model": GOOGLE_IMAGE}] if trusted and image_enabled else [],
        "speech": [{"provider": "google", "model": GOOGLE_SPEECH,
                    "voices_by_language": {"ru": list(GOOGLE_VOICES), "en": list(GOOGLE_VOICES)}}]
        if trusted and speech_enabled else [],
    }
    if trusted and funded and settings.video_openai_media_enabled:
        available = (openai_media.available_profiles(settings) if check_gateway else
                     {"image": openai_media.IMAGE_MODEL, "speech": openai_media.SPEECH_MODEL})
        if "image" in available:
            profiles["image"].append({"provider": "openai", "model": available["image"]})
        if "speech" in available and settings.video_speech_enabled:
            profiles["speech"].append({"provider": "openai", "model": available["speech"],
                                       "voices_by_language": {key[:2]: [voice] for key, voice in openai_media.VOICES.items()}})
    return profiles


def require_generation_profile(profile: GenerationProfile | None, allowed: dict) -> None:
    if profile is None:
        return
    for stage, selected in (("image", profile.image), ("speech", profile.speech)):
        if selected is None:
            continue
        model = next((entry for entry in allowed[stage]
                      if (entry["provider"], entry["model"]) == (selected.provider, selected.model)), None)
        if model is None:
            raise video_error("VIDEO_GENERATION_PROFILE_UNAVAILABLE",
                              f"The selected {stage} route is unavailable on the funded gateway")
        if stage == "speech" and any(voice not in model["voices_by_language"].get(language, ())
                                     for language, voice in selected.voices_by_language.items()):
            raise video_error("VIDEO_GENERATION_PROFILE_INCOMPATIBLE", "A selected voice is unavailable for its language")
