"""Resolve public credits from trusted, tenant-scoped media evidence."""

from sqlalchemy import cast, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB

from postbridge.models.domain import MaterialSelectionOrm
from postbridge.services.video_media import video_error


CREDIT_FIELDS = ("record_url", "license", "creator", "credit")


def _credits(frames):
    for frame in frames:
        if isinstance(frame, dict) and all(isinstance(frame.get(field), str) and frame[field] for field in CREDIT_FIELDS):
            yield {field: frame[field] for field in ("asset_id", *CREDIT_FIELDS) if field in frame}


def _used_assets(scenes):
    return list(dict.fromkeys(scene["asset_id"] for scene in scenes if scene.get("asset_id")
                              and not (scene.get("regenerate_image") or scene.get("regenerate_video"))))


def saved_frame_sources(revision, progress):
    options = revision.production_options or {}
    if "frame_sources" in options:
        return list(_credits(options["frame_sources"]))
    return list(_credits((progress.get("material_selection") or {}).get("frames") or []))


def _selection_matches_assets(session, asset_ids):
    if session.get_bind().dialect.name == "sqlite":
        frames = func.json_each(MaterialSelectionOrm.snapshot, "$.frames").table_valued("value")
        return select(1).select_from(frames).where(func.json_extract(frames.c.value, "$.asset_id").in_(asset_ids)).exists()
    snapshot = cast(MaterialSelectionOrm.snapshot, JSONB)
    return or_(*(snapshot.contains({"frames": [{"asset_id": asset_id}]}) for asset_id in asset_ids))


def resolve_frame_sources(session, tenant_id, scenes, preferred):
    """Keep the original receipt where present. Resolve new assets only from verified catalogue records."""
    asset_ids = _used_assets(scenes)
    verified = {frame["asset_id"]: frame for frame in _credits(preferred) if frame.get("asset_id") in asset_ids}
    missing = set(asset_ids) - verified.keys()
    if missing:
        snapshots = session.scalars(select(MaterialSelectionOrm.snapshot).where(
            MaterialSelectionOrm.tenant_id == tenant_id,
            _selection_matches_assets(session, sorted(missing)),
        ))
        for snapshot in snapshots:
            for frame in _credits(snapshot.get("frames", [])):
                asset_id = frame.get("asset_id")
                if asset_id not in missing:
                    continue
                if asset_id in verified and verified[asset_id] != frame:
                    raise video_error("VIDEO_MATERIAL_PROVENANCE_CONFLICT",
                                      "The material has more than one verified source. Choose an unambiguous asset.")
                verified[asset_id] = frame
    return [verified[asset_id] for asset_id in asset_ids if asset_id in verified]


def completed_frame_sources(revision, progress):
    """Look at the rendered manifest before adding credits to a post."""
    asset_ids = _used_assets(progress.get("scenes") or revision.scenes)
    by_asset = {frame.get("asset_id"): frame for frame in saved_frame_sources(revision, progress)}
    return [by_asset[asset_id] for asset_id in asset_ids if asset_id in by_asset]
