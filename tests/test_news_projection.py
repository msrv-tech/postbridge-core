from uuid import uuid4

from postbridge.db import SESSION_LOCAL
from postbridge.models.domain import (ChannelOrm, ContentItemOrm, PublicationPlanOrm, PublicationTargetOrm,
    RssFeedOrm, TenantOrm, VideoPostDraftOrm, VideoProjectOrm, VideoPublicationApprovalOrm, VideoRevisionOrm)
from postbridge.services.postbridge_workspace_content import _dump_extra
from tests.test_service_internal import _headers, client, reset_db


def identifier():
    return str(uuid4())


def test_standalone_shorts_reads_only_complete_owned_approval(client):
    tenant, foreign, source, destination, telegram = (identifier() for _ in range(5))
    feed, other_feed = identifier(), identifier()
    with SESSION_LOCAL() as db:
        db.add_all([TenantOrm(id=tenant, name="News"), TenantOrm(id=foreign, name="Other")])
        db.flush()
        for channel_id, platform, kind in ((source, "postbridge", "source"),
                (destination, "youtube", "destination"), (telegram, "telegram", "destination")):
            db.add(ChannelOrm(id=channel_id, tenant_id=tenant, platform=platform, kind=kind,
                              title=platform, status="connected"))
        db.flush()
        db.add_all([RssFeedOrm(id=feed, tenant_id=tenant, source_channel_id=source, secret_token="local"),
                    RssFeedOrm(id=other_feed, tenant_id=tenant, source_channel_id=telegram, secret_token="local")])

        def candidate(*, editorial=False, visibility="public", format="short", approval=True, other_plan=False):
            content, project, revision, receipt, plan = (identifier() for _ in range(5))
            origin = {"project_id": project, "version": 1, "output_asset_id": identifier()}
            db.add(VideoProjectOrm(id=project, tenant_id=tenant, request_key=project, brief="Synthetic"))
            db.add(ContentItemOrm(id=content, tenant_id=tenant, source_type="postbridge", status="published",
                body_structured_json=_dump_extra({"video_origin": origin,
                    **({"live_sync_source_core_channel_id": source} if editorial else {})})))
            db.flush()
            db.add(VideoRevisionOrm(id=revision, tenant_id=tenant, project_id=project, version=1, request_key=revision))
            db.add(PublicationPlanOrm(id=plan, tenant_id=tenant, content_item_id=content, strategy="immediate", status="scheduled"))
            db.flush()
            db.add(VideoPostDraftOrm(id=receipt, tenant_id=tenant, revision_id=revision, content_item_id=content, caption="Synthetic"))
            db.add(PublicationTargetOrm(id=identifier(), tenant_id=tenant, publication_plan_id=plan,
                channel_id=destination, platform="youtube", status="published", external_post_id="synthetic01"))
            db.flush()
            if approval:
                db.add(VideoPublicationApprovalOrm(id=identifier(), tenant_id=tenant, post_draft_id=receipt,
                    publication_plan_id=plan, snapshot={**origin, "destinations": {destination: {
                        "platform": "youtube", "options": {"format": format, "visibility": visibility}}}}))
            if other_plan:
                second_plan = identifier()
                db.add(PublicationPlanOrm(id=second_plan, tenant_id=tenant, content_item_id=content,
                                          strategy="immediate", status="scheduled"))
                db.flush()
                db.add(PublicationTargetOrm(id=identifier(), tenant_id=tenant, publication_plan_id=second_plan,
                    channel_id=telegram, platform="telegram", status="failed"))
            return content

        public, unlisted = candidate(), candidate(visibility="unlisted")
        others = [candidate(editorial=True), candidate(format="video"), candidate(approval=False), candidate(other_plan=True)]
        db.commit()

    path = "/internal/service/news/standalone-shorts"
    body = {"feed_id": feed, "content_ids": [public, unlisted, *others]}
    assert client.post(path, headers=_headers(tenant), json=body).json() == {"items": {
        public: {"public_youtube_id": "synthetic01"}, unlisted: {"public_youtube_id": None},
    }}
    assert client.post(path, headers=_headers(tenant), json={**body, "feed_id": other_feed}).json() == {"items": {}}
    assert client.post(path, headers=_headers(foreign), json=body).json() == {"items": {}}
    assert client.post(path, headers={"X-Tenant-Id": tenant}, json=body).status_code == 403
    assert client.post(path, headers=_headers(tenant), json={**body, "content_ids": [public] * 201}).status_code == 422
