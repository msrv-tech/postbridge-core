"""Read the narrow publication evidence used by a native editorial feed."""

import re

from sqlalchemy import select

from postbridge.models.domain import (
    ChannelOrm, ContentItemOrm, PublicationPlanOrm, PublicationTargetOrm, RssFeedOrm,
    VideoPostDraftOrm, VideoPublicationApprovalOrm, VideoRevisionOrm,
)
from postbridge.services.postbridge_workspace_content import SOURCE_TYPE, _load_extra


def standalone_shorts(session, *, tenant_id: str, feed_id: str, content_ids: list[str]) -> dict:
    feed = session.scalar(select(RssFeedOrm.id).join(ChannelOrm, ChannelOrm.id == RssFeedOrm.source_channel_id).where(
        RssFeedOrm.id == feed_id, RssFeedOrm.tenant_id == tenant_id,
        ChannelOrm.tenant_id == tenant_id, ChannelOrm.platform == "postbridge",
    ))
    if not feed:
        return {}
    candidates = session.execute(select(ContentItemOrm, VideoRevisionOrm, VideoPublicationApprovalOrm)
        .join(VideoPostDraftOrm, VideoPostDraftOrm.content_item_id == ContentItemOrm.id)
        .join(VideoRevisionOrm, VideoRevisionOrm.id == VideoPostDraftOrm.revision_id)
        .join(VideoPublicationApprovalOrm, VideoPublicationApprovalOrm.post_draft_id == VideoPostDraftOrm.id)
        .join(PublicationPlanOrm, PublicationPlanOrm.id == VideoPublicationApprovalOrm.publication_plan_id)
        .where(ContentItemOrm.id.in_(content_ids), ContentItemOrm.tenant_id == tenant_id,
               ContentItemOrm.source_type == SOURCE_TYPE, ContentItemOrm.status == "published",
               VideoPostDraftOrm.tenant_id == tenant_id, VideoRevisionOrm.tenant_id == tenant_id,
               VideoPublicationApprovalOrm.tenant_id == tenant_id, PublicationPlanOrm.tenant_id == tenant_id,
               PublicationPlanOrm.content_item_id == ContentItemOrm.id)).all()
    if not candidates:
        return {}
    targets = {}
    for content_id, target in session.execute(select(PublicationPlanOrm.content_item_id, PublicationTargetOrm)
            .join(PublicationTargetOrm, PublicationTargetOrm.publication_plan_id == PublicationPlanOrm.id)
            .where(PublicationPlanOrm.content_item_id.in_([content.id for content, _, _ in candidates]),
                   PublicationPlanOrm.tenant_id == tenant_id, PublicationTargetOrm.tenant_id == tenant_id)):
        targets.setdefault(content_id, []).append(target)

    result = {}
    for content, revision, approval in candidates:
        extra = _load_extra(content.body_structured_json)
        origin = extra.get("video_origin")
        snapshot = approval.snapshot
        if (extra.get("live_sync_source_core_channel_id") or not isinstance(origin, dict)
                or origin.get("project_id") != revision.project_id or origin.get("version") != revision.version
                or not isinstance(snapshot, dict) or snapshot.get("project_id") != revision.project_id
                or snapshot.get("version") != revision.version or not origin.get("output_asset_id")
                or origin.get("output_asset_id") != snapshot.get("output_asset_id")):
            continue
        destinations = snapshot.get("destinations")
        rows = targets.get(content.id, ())
        if not isinstance(destinations, dict) or len(destinations) != 1 or len(rows) != 1:
            continue
        target = rows[0]
        destination = destinations.get(target.channel_id)
        if (target.publication_plan_id != approval.publication_plan_id or target.platform != "youtube"
                or not isinstance(destination, dict) or destination.get("platform") != "youtube"):
            continue
        options = destination.get("options")
        if not isinstance(options, dict) or options.get("format") != "short":
            continue
        provider_id = target.external_post_id or ""
        public_id = provider_id if (options.get("visibility") == "public" and target.status == "published"
                                    and re.fullmatch(r"[A-Za-z0-9_-]{11}", provider_id)) else None
        result[content.id] = {"public_youtube_id": public_id}
    return result
