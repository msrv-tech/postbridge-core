"""Read-only validation of buffered outputs through the ordinary publication contracts."""

import json
from pathlib import Path
from types import SimpleNamespace

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import select

from postbridge.config import get_settings
from postbridge.domain.errors import ValidationError
from postbridge.domain.models import PostPayload
from postbridge.integrations.platform_policy import is_platform_enabled
from postbridge.models.ready_release import ReadyReleaseOrm
from postbridge.models.domain import BridgeOrm, ContentItemOrm, MediaAssetOrm, MediaGenerationJobOrm, PublicationPlanOrm, VideoPostDraftOrm
from postbridge.infrastructure.media_storage import _s3_client, managed_media_url
from postbridge.services import editorial_media, video_auto_publication
from postbridge.services.postbridge_workspace_content import SOURCE_TYPE, _load_extra
from postbridge.services.publication_target_executor import _set_article_media
from postbridge.services.video_media import video_error
from postbridge.services.video_publication import approval_for_content, publication_view


def stored_asset_available(asset):
    settings = get_settings()
    if not asset or not asset.byte_size:
        return False
    try:
        if settings.media_storage_type == "s3":
            result = _s3_client(settings).head_object(Bucket=settings.s3_bucket, Key=asset.object_key)
            return result.get("ContentLength") == asset.byte_size
        if settings.media_storage_type == "local":
            root = Path(settings.media_storage_path).resolve()
            path = (root / asset.object_key).resolve()
            return path.is_relative_to(root) and path.is_file() and path.stat().st_size == asset.byte_size
    except (OSError, BotoCoreError, ClientError):
        return False
    return False


def shortage_stage(code):
    if code.startswith("BILLING_") or "BUDGET" in code or code == "VIDEO_RECONCILIATION_REQUIRED":
        return "budget"
    if code in {
        "READY_BUFFER_INPUT_FORMAT_UNSUPPORTED", "VIDEO_SCHEDULE_INVALID", "VIDEO_BRIDGE_UNSUPPORTED",
        "VIDEO_BRIDGE_SETTINGS_INVALID", "VIDEO_AUTO_LANGUAGE_UNMAPPED", "VIDEO_DESTINATION_OPTIONS_INVALID",
        "VIDEO_CAPTION_TOO_LONG", "VIDEO_DELIVERY_FILE_TOO_LARGE", "VIDEO_PUBLIC_MEDIA_REQUIRED",
    }:
        return "format"
    if code.startswith("MATERIAL_") or code in {
        "MATERIALS_UNAVAILABLE", "READY_BUFFER_MATERIALS_CHANGED", "READY_BUFFER_MATERIALS_UNAVAILABLE",
        "EDITORIAL_MEDIA_IMAGE_REQUIRED",
    }:
        if code not in {"MATERIAL_ACTOR_REVOKED", "MATERIAL_AUTH_SERVICE_UNAVAILABLE"}:
            return "materials"
    if code.startswith(("EDITORIAL_MEDIA_CONSENT", "EDITORIAL_MEDIA_BRIDGE", "EDITORIAL_MEDIA_REVIEW", "VIDEO_BRIDGE",
                        "VIDEO_DESTINATION", "VIDEO_AUTO_PUBLICATION")) or code in {
        "MATERIAL_ACTOR_REVOKED", "MATERIAL_AUTH_SERVICE_UNAVAILABLE", "VIDEO_CONSENT_REQUIRED",
        "VIDEO_SCHEDULE_ACTOR_REVOKED", "VIDEO_STUDIO_DISABLED", "VIDEO_PUBLICATION_DISABLED",
        "READY_BUFFER_POLICY_CHANGED",
    }:
        return "approval"
    return "production"


def assert_production_route(session, task):
    if task.mode != "video_autopilot":
        editorial_media._route(session, task)
        return
    from postbridge.services.material_selections import _assert_actor
    from postbridge.services.video_bridges import context_for
    from postbridge.services.video_publication import assert_destination_credentials

    settings = get_settings()
    if not settings.video_studio_enabled:
        raise video_error("VIDEO_STUDIO_DISABLED", "Video production is not enabled")
    if not settings.video_publication_enabled:
        raise video_error("VIDEO_PUBLICATION_DISABLED", "Video publication is not enabled")
    _assert_actor(task)
    saved = json.loads(task.task_config_json or "{}").get("auto_publication")
    if not saved:
        raise video_error("VIDEO_AUTO_PUBLICATION_REVOKED", "Automatic publication consent is absent")
    try:
        policy = video_auto_publication.AutoPublicationPolicy.model_validate(saved)
    except ValueError:
        raise video_error("VIDEO_CONSENT_REQUIRED", "Review automatic publication consent") from None
    post = SimpleNamespace(title=None, body_markdown="Video", body_structured_json=None)
    destinations = {}
    for bridge_id in policy.bridge_ids:
        bridge = session.get(BridgeOrm, bridge_id, populate_existing=True)
        if not bridge or bridge.tenant_id != task.tenant_id or bridge.source_channel_id != task.channel_id:
            raise video_error("VIDEO_BRIDGE_UNAVAILABLE", "The reviewed video bridge is unavailable")
        target, _, context = context_for(session, task.tenant_id, bridge, post)
        if context["settings_hash"] != policy.expected_bridges[bridge_id]:
            raise video_error("VIDEO_BRIDGE_CHANGED", "Review the changed video bridge")
        if target.platform == "tiktok":
            raise video_error("VIDEO_BRIDGE_UNSUPPORTED", "This destination requires approval per video")
        if not is_platform_enabled(target.platform):
            raise video_error("VIDEO_DESTINATION_UNAVAILABLE", "The selected video platform is unavailable")
        assert_destination_credentials(session, task.tenant_id, target, active_only=True)
        destinations[bridge_id] = target.id
    groups = policy.language_bridge_ids.values() if policy.language_bridge_ids else [policy.bridge_ids]
    for group in groups:
        if len({destinations[key] for key in group}) != len(group):
            raise video_error("VIDEO_DESTINATION_OPTIONS_INVALID", "Choose one bridge per video destination")


def assert_material_input(session, task, material, *, generate_image=False):
    ids = material["asset_ids"]
    assets = session.scalars(select(MediaAssetOrm).where(
        MediaAssetOrm.tenant_id == task.tenant_id, MediaAssetOrm.id.in_(ids))).all()
    if not assets or len(assets) != len(ids) or not all(stored_asset_available(asset) for asset in assets):
        raise ValidationError(code="READY_BUFFER_MATERIALS_UNAVAILABLE",
                              message="Wait for the verified managed material inputs")
    permitted = {"image/jpeg", "image/png"}
    if task.mode == "video_autopilot" or generate_image:
        permitted.add("image/webp")
    if any(asset.content_type not in permitted for asset in assets):
        raise ValidationError(code="READY_BUFFER_INPUT_FORMAT_UNSUPPORTED",
                              message="The verified material format does not match this schedule")



def _video_snapshot(session, task, receipt, material, *, prepared=False):
    run_id = receipt.get("run_id")
    execution = video_auto_publication.execution(session, task.tenant_id, run_id)
    if execution.task_id != task.id:
        raise video_error("VIDEO_SCHEDULE_NOT_FOUND", "Output does not belong to this schedule")
    original_input = execution.input_snapshot.get("material_selection") or {}
    original_assets = {frame["asset_id"] for frame in original_input.get("frames", [])}
    if not original_assets and not original_input:
        original_assets = {scene["asset_id"] for scene in execution.input_snapshot.get("video", {}).get("scenes", [])
                           if scene.get("asset_id")}
    if not prepared and original_assets != set(material["asset_ids"]):
        raise video_error("VIDEO_OUTPUT_CHANGED", "Completed video does not use this verified material set")
    policy = video_auto_publication.assert_policy(session, task.tenant_id, execution)
    revisions = video_auto_publication.execution_revisions(session, execution)
    languages = {revision.production_options.get("language", "ru") for revision in revisions}
    template = execution.input_snapshot.get("video") or {}
    requested_languages = set(policy.language_bridge_ids)
    if not requested_languages and template:
        requested_languages = {template.get("language", "ru")}
        requested_languages.update(variant["language"] for variant in execution.input_snapshot.get("variants", []))
    if requested_languages and languages != requested_languages:
        raise video_error("VIDEO_NOT_READY", "Wait for all approved language outputs")
    outputs = []
    for revision in revisions:
        post_id = session.scalar(select(VideoPostDraftOrm.content_item_id).where(
            VideoPostDraftOrm.revision_id == revision.id, VideoPostDraftOrm.tenant_id == task.tenant_id))
        post = session.get(ContentItemOrm, post_id, populate_existing=True) if post_id else None
        if not post or post.tenant_id != task.tenant_id or post.status != "draft" or approval_for_content(session, post.id):
            raise video_error("VIDEO_NOT_READY", "Wait for the unassigned draft of each completed variant")
        approved = video_auto_publication.auto_approval(session, task.tenant_id, run_id, post.id)
        view = publication_view(session, task.tenant_id, post.id)
        if not view["enabled"] or not stored_asset_available(session.get(MediaAssetOrm, view["snapshot"]["output_asset_id"])):
            raise video_error("VIDEO_NOT_READY", "The ready MP4 or approved delivery capability is unavailable")
        outputs.append({"content_item_id": post.id, "revision_id": revision.id, "version": revision.version,
                        "language": revision.production_options.get("language", "ru"),
                        "approval": approved.model_dump(mode="json")})
    return {"kind": "video", "run_id": run_id, "outputs": outputs, "publish_at": execution.input_snapshot.get("publish_at")}


def _editorial_snapshot(session, task, receipt, material):
    content_id = receipt.get("content_item_id")
    content = session.get(ContentItemOrm, content_id, populate_existing=True) if content_id else None
    if not content or content.tenant_id != task.tenant_id or content.source_type != SOURCE_TYPE or content.status != "draft":
        raise editorial_media._diagnostic("DRAFT_REQUIRED", "Wait for an unassigned draft from this workspace")
    consent, bridge, target = editorial_media._route(session, task)
    if _load_extra(content.body_structured_json).get("scheduled_publish_at") or session.scalar(
        select(PublicationPlanOrm.id).where(PublicationPlanOrm.tenant_id == task.tenant_id,
            PublicationPlanOrm.content_item_id == content.id).limit(1)
    ):
        raise editorial_media._diagnostic("REVIEW_REQUIRED", "The draft already has a publication plan")
    post = PostPayload(content.id, content.body_markdown or "", content.media_url, content.media_urls)
    _set_article_media(session, content, post)
    if not post.text.strip():
        raise editorial_media._diagnostic("DRAFT_REQUIRED", "The draft needs publishable text")
    editorial_media._check_image(post)
    media_ids = material["asset_ids"]
    if material.get("source_mode") == "prepared_editorial":
        from postbridge.services import editorial_fiction
        from postbridge.services.ready_release_buffer import _buffer

        if receipt.get("fiction"):
            item = session.get(ReadyReleaseOrm, receipt.get("fiction_release_id"))
            if not item or item.task_id != task.id or item.material != material or item.issue["production_receipt"] != receipt:
                raise editorial_fiction.failure("REVIEW_REQUIRED", "The reviewed occurrence is unavailable")
            editorial_fiction.current_scene(session, task, _buffer(session, task), item, content)
        elif editorial_fiction.profile_for(task) is not None:
            raise editorial_fiction.failure("REVIEW_REQUIRED", "The draft lacks a reviewed scene")
    if job_id := receipt.get("media_job_id"):
        job = session.get(MediaGenerationJobOrm, job_id, populate_existing=True)
        if (not job or job.tenant_id != task.tenant_id or job.content_item_id != content.id
                or job.status != "completed" or not job.media_asset_id
                or not (job.request_payload or {}).get("_editorial_image_billed")):
            raise editorial_media._diagnostic("IMAGE_REQUIRED", "Wait for the generated image and its billing receipt")
        if material.get("source_mode") == "prepared_editorial":
            from postbridge.services.prepared_editorial_stock import editorial_policy_is_current, matches_draft

            if (not receipt.get("release_id") or job.request_payload.get("ready_buffer_release_id") != receipt["release_id"]
                    or not matches_draft(job, content, receipt)
                    or not editorial_policy_is_current(session, task, receipt)):
                raise editorial_media._diagnostic("REVIEW_REQUIRED", "The original editorial draft no longer matches")
        elif _load_extra(content.body_structured_json).get("material_selection_version") != material["evidence_id"]:
            raise editorial_media._diagnostic("IMAGE_REQUIRED", "The generated image belongs to a different source selection")
        media_ids = [job.media_asset_id]
    assets = [session.get(MediaAssetOrm, asset_id) for asset_id in media_ids]
    if (len(assets) != 1 or not assets[0] or assets[0].tenant_id != task.tenant_id
            or set(post.article_media) != {managed_media_url(assets[0].id, assets[0].object_key)}):
        raise editorial_media._diagnostic("IMAGE_REQUIRED", "The draft uses a different managed image")
    return {"kind": "editorial", "content_item_id": content.id, "material_ids": material["asset_ids"],
            "image_asset_id": assets[0].id,
            "content_hash": editorial_media._content_fingerprint(content, post), "bridge_id": bridge.id,
            "target_channel_id": target.id, "consent": consent.model_dump(mode="json")}


def inspect_existing_issue(session, task, receipt, material):
    """Call before readiness and again before binding, using Core's existing checks."""
    if material.get("managed_output") is True:
        from postbridge.services.managed_editorial_output import approved_snapshot

        return approved_snapshot(session, task, receipt, material)
    if material.get("source_mode") == "prepared_video":
        from postbridge.services.prepared_video_stock import approved_snapshot
        from postbridge.models.ready_release import ReadyReleaseOrm

        execution = video_auto_publication.execution(session, task.tenant_id, receipt.get("run_id"))
        item = session.get(ReadyReleaseOrm, execution.input_snapshot.get("ready_buffer_release_id"))
        if not item or item.task_id != task.id or item.material != material or item.issue.get("production_receipt") != receipt:
            raise video_error("VIDEO_NOT_READY", "The ready video preparation is unavailable")
        return approved_snapshot(session, task, item)
    if receipt.get("verified_source"):
        from postbridge.services.ready_release_buffer import _buffer, _error
        from postbridge.services.ready_release_refill import material_snapshot

        row = _buffer(session, task)
        if not row or not material_snapshot(session, task, row, material):
            raise _error("MATERIALS_CHANGED", "The verified source evidence no longer matches the schedule")
    if task.mode == "video_autopilot" and receipt.get("kind") == "video":
        return _video_snapshot(session, task, receipt, material)
    if editorial_media.STRATEGY in json.loads(task.task_config_json or "{}") and receipt.get("kind") == "editorial":
        return _editorial_snapshot(session, task, receipt, material)
    raise video_error("VIDEO_NOT_READY", "The production receipt does not match this schedule")
