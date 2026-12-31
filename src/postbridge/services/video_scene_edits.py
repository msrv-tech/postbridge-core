"""Preview and apply ordered scene edits using the existing immutable revision lifecycle."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, ValidationError as SchemaError, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from postbridge.models.domain import VideoMaterialOrm, VideoProductionJobOrm, VideoRevisionOrm
from postbridge.services import video_studio as studio
from postbridge.services.video_frame_sources import CREDIT_FIELDS, resolve_frame_sources, saved_frame_sources
from postbridge.services.video_media import video_error
from postbridge.services.video_publication import fingerprint

SceneID = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9:_-]+$")]
PATCH_FIELDS = frozenset({
    "asset_id", "duration_seconds", "caption", "narration_text", "effect", "motion", "transition",
    "source_start_seconds", "image_prompt", "regenerate_image", "regenerate_video", "generation_kind",
})
DIFF_FIELDS = tuple(sorted(PATCH_FIELDS | {"speech_asset_id"}))


class _Operation(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RemoveScene(_Operation):
    op: Literal["remove"]
    scene_id: SceneID


class InsertScene(_Operation):
    op: Literal["insert"]
    after_scene_id: SceneID | None
    scene: studio.VideoScene

    @model_validator(mode="after")
    def check_server_fields(self):
        if self.scene.model_fields_set & {"scene_id", "speech_asset_id"}:
            raise ValueError("The server assigns scene IDs and speech assets")
        return self


class MoveScene(_Operation):
    op: Literal["move"]
    scene_id: SceneID
    after_scene_id: SceneID | None


class UpdateScene(_Operation):
    op: Literal["update"]
    scene_id: SceneID
    patch: dict

    @model_validator(mode="after")
    def check_patch_fields(self):
        if not self.patch or self.patch.keys() - PATCH_FIELDS:
            raise ValueError("Choose supported scene fields to update")
        return self


Operation = Annotated[RemoveScene | InsertScene | MoveScene | UpdateScene, Field(discriminator="op")]


class SceneEdits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    operations: list[Operation] = Field(min_length=1, max_length=24)


class ApplySceneEdits(SceneEdits):
    preview_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    request_key: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9:_-]+$")
    billing_reservation_id: str | None = Field(default=None, min_length=36, max_length=36)
    billing_budget_units: int = Field(default=0, ge=0, le=100_000_000)


def _position(scenes, scene_id):
    for index, scene in enumerate(scenes):
        if scene["scene_id"] == scene_id:
            return index
    raise video_error("VIDEO_INVALID_EDIT", "A scene or its anchor no longer exists in this edit")


def _insertion_position(scenes, anchor):
    return 0 if anchor is None else _position(scenes, anchor) + 1


def _update(scene, patch):
    if "asset_id" in patch and scene.get("asset_id") != patch["asset_id"]:
        for key in ("source_start_seconds", "regenerate_image", "regenerate_video", "generation_kind",
                    "visual_description", "image_prompt"):
            scene.pop(key, None)
    if "narration_text" in patch and (scene.get("narration_text") or "") != (patch["narration_text"] or ""):
        scene.pop("speech_asset_id", None)
    if patch.get("regenerate_image"):
        scene.pop("regenerate_video", None)
    if patch.get("regenerate_video"):
        scene.pop("regenerate_image", None)
    scene.update(patch)


def _apply_operations(before, operations, *, revision_id, intent):
    scenes = [dict(scene) for scene in before]
    for ordinal, operation in enumerate(operations):
        if isinstance(operation, InsertScene):
            scene = operation.scene.model_dump(exclude_none=True)
            scene["scene_id"] = str(uuid5(NAMESPACE_URL, f"postbridge-scene-edit:{revision_id}:{intent}:{ordinal}"))
            scenes.insert(_insertion_position(scenes, operation.after_scene_id), scene)
        else:
            index = _position(scenes, operation.scene_id)
            if isinstance(operation, RemoveScene):
                scenes.pop(index)
            elif isinstance(operation, MoveScene):
                scene = scenes.pop(index)
                scenes.insert(_insertion_position(scenes, operation.after_scene_id), scene)
            else:
                _update(scenes[index], operation.patch)
    if not scenes:
        raise video_error("VIDEO_INVALID_EDIT", "A video must keep at least one scene")
    return scenes


def _snapshot(scenes, frame_sources):
    sources = {frame["asset_id"]: [{key: frame[key] for key in CREDIT_FIELDS}] for frame in frame_sources}
    return {
        scene["scene_id"]: {"position": index, **{key: scene.get(key) for key in DIFF_FIELDS},
                            "attributions": [] if scene.get("regenerate_image") or scene.get("regenerate_video")
                            else sources.get(scene.get("asset_id"), [])}
        for index, scene in enumerate(scenes, 1)
    }


def _preview(session, project, payload):
    if project.current_version != payload.expected_version:
        raise video_error("VIDEO_VERSION_CONFLICT", "The project changed; refresh before editing")
    if project.current_version >= 100:
        raise video_error("VIDEO_REVISION_LIMIT", "This project has reached its revision limit")
    revision = session.scalar(select(VideoRevisionOrm).where(
        VideoRevisionOrm.project_id == project.id, VideoRevisionOrm.version == project.current_version))
    job = session.scalar(select(VideoProductionJobOrm).where(VideoProductionJobOrm.revision_id == revision.id))
    progress = job.progress_json or {} if job else {}
    before = [studio.VideoScene.model_validate({
        key: value for key, value in scene.items() if key in studio.VideoScene.model_fields
    }).model_dump(exclude_none=True) for scene in studio.editable_revision_scenes(session, revision, progress)]
    intent = fingerprint([operation.model_dump(mode="json", exclude_unset=True) for operation in payload.operations])
    modified = _apply_operations(before, payload.operations, revision_id=revision.id, intent=intent)
    options = revision.production_options or {}
    inherited_keys = ("language", "duration_seconds", "style", "template", "brand_name", "brand_color", "outro", "voice", "voice_style")
    if studio.get_settings().postbridge_app_mode != "saas":
        inherited_keys += ("generation_profile",)
    try:
        # Use the same input validation as normal revisions, including the total duration limit.
        production = studio.VideoCreate(
            brief=project.brief, request_key="scene-edit-preview", mode="manual",
            narration_enabled=any(scene.get("narration_text") and not scene.get("speech_asset_id") for scene in modified),
            scenes=modified, **{key: options[key] for key in inherited_keys if key in options},
        )
    except SchemaError as exc:
        raise video_error("VIDEO_INVALID_EDIT", "Check the scene fields, number of scenes and video duration") from exc
    after = [scene.model_dump(exclude_none=True) for scene in production.scenes]
    studio._check_assets(session, project.tenant_id, after)
    previous_assets = {scene.get("asset_id") for scene in before}
    new_assets = {scene["asset_id"] for scene in after if scene.get("asset_id")} - previous_assets
    previous_frames = saved_frame_sources(revision, progress)
    frame_sources = resolve_frame_sources(session, project.tenant_id, after, previous_frames)
    catalogued = {frame["asset_id"] for frame in frame_sources}
    if new_assets - catalogued:
        admitted = set(session.scalars(select(VideoMaterialOrm.asset_id).where(
            VideoMaterialOrm.tenant_id == project.tenant_id, VideoMaterialOrm.asset_id.in_(new_assets - catalogued))))
        if new_assets - catalogued - admitted:
            raise video_error("VIDEO_ASSET_NOT_FOUND", "Choose a managed material from this workspace library")
    old, new = _snapshot(before, previous_frames), _snapshot(after, frame_sources)
    changes = [{"scene_id": scene_id, "before": old.get(scene_id), "after": new.get(scene_id)}
               for scene_id in dict.fromkeys([*old, *new]) if old.get(scene_id) != new.get(scene_id)]
    if not changes:
        raise video_error("VIDEO_INVALID_EDIT", "The requested edit leaves all scenes unchanged")
    public_production = production.model_dump(mode="json", exclude_none=True, exclude={
        "brief", "request_key", "billing_budget_units", "billing_reservation_id",
    })
    preview = {
        "project_id": project.id, "expected_version": project.current_version, "next_version": project.current_version + 1,
        "duration_seconds_before": sum(scene["duration_seconds"] for scene in before),
        "duration_seconds_after": sum(scene["duration_seconds"] for scene in after),
        "order_before": list(old), "order_after": list(new), "changes": changes, "production": public_production,
    }
    preview["preview_hash"] = fingerprint({"revision_id": revision.id, "intent": intent, "preview": preview})
    return preview, production, frame_sources


def preview_scene_edits(session: Session, tenant_id: str, project_id: str, payload: SceneEdits) -> dict:
    studio.require_enabled()
    project = studio._project(session, tenant_id, project_id)
    preview, _, _ = _preview(session, project, payload)
    return preview


def apply_scene_edits(session: Session, tenant_id: str, project_id: str, payload: ApplySceneEdits, *, platform_mode=None) -> dict:
    studio.require_enabled()
    if payload.request_key.startswith("agent-video:"):
        raise video_error("VIDEO_REQUEST_CONFLICT", "Agent video request keys belong to their scheduled run")
    project = studio._project(session, tenant_id, project_id, lock=True)
    intent = fingerprint(payload.model_dump(mode="json", exclude_unset=True, exclude={
        "request_key", "billing_reservation_id", "billing_budget_units",
    }))
    prior = session.scalar(select(VideoRevisionOrm).where(
        VideoRevisionOrm.tenant_id == tenant_id, VideoRevisionOrm.request_key == payload.request_key))
    if prior:
        receipt = (prior.production_options or {}).get("scene_edit_receipt") or {}
        if prior.project_id != project_id or receipt.get("intent") != intent:
            raise video_error("VIDEO_REQUEST_CONFLICT", "This request was already used with different edits")
        session.rollback()
        return {**receipt["result"], "idempotent_replay": True}
    preview, production, frame_sources = _preview(session, project, payload)
    if preview["preview_hash"] != payload.preview_hash:
        raise video_error("VIDEO_PREVIEW_CONFLICT", "The edit changed; preview it again before applying")
    project.current_version += 1
    project.updated_at = datetime.now(UTC)
    production = production.model_copy(update={
        "request_key": payload.request_key, "billing_reservation_id": payload.billing_reservation_id,
        "billing_budget_units": payload.billing_budget_units,
    })
    revision, job = studio._add_revision(session, project, production, frame_sources=frame_sources, platform_mode=platform_mode, scene_edit=True)
    result = {"project_id": project.id, "revision_id": revision.id, "version": revision.version,
              "job_id": job.id, "preview": preview, "idempotent_replay": False}
    revision.production_options = {**revision.production_options, "scene_edit_receipt": {"intent": intent, "result": result}}
    session.commit()
    return result
