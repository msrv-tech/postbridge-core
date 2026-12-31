"""Hosted-only reattachment using original plans and an independent durable witness."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import json
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from postbridge.api.main import app
from postbridge.db import Base, ENGINE, get_db_session
from postbridge.infrastructure.crypto.credentials import encrypt_credential_secret
from postbridge.models.domain import (
    BridgeOrm, ChannelCredentialOrm, ChannelOrm, ContentItemOrm, PublicationPlanOrm,
    PublicationTargetOrm, TenantOrm, VideoDeliveryStateOrm, VideoPublicationApprovalOrm, VideoTargetRecoveryOrm,
)
from postbridge.services import video_target_recovery
from postbridge.domain.errors import ValidationError
from postbridge.services.publication_target_executor import PublicationTargetExecutor, claim_publication_target_pending
from postbridge.services.video_publication import (
    ApproveVideoPublication, approval_for_content, approve_publication, approved_payload, fingerprint, publication_view,
)
from postbridge.services.youtube_data import purge_channel_data
from tests.test_video_post_drafts import ready  # noqa: F401
from tests.test_video_publication import publication  # noqa: F401
from tests.test_video_studio import PNG

OWNER = "synthetic-owner"
CHANNEL = "UC" + "A" * 22
WORKSPACE = "synthetic-workspace"
KEY = "synthetic-recovery-1"


@pytest.fixture
def state(monkeypatch, tmp_path):
    from postbridge.services.video_studio import store_video_material
    from postbridge.workers import video_tasks

    assert ENGINE.url.get_backend_name() == "postgresql" and ENGINE.url.database.endswith("_test")
    monkeypatch.setenv("VIDEO_STUDIO_ENABLED", "1")
    monkeypatch.setenv("MEDIA_STORAGE_TYPE", "local")
    monkeypatch.setenv("MEDIA_STORAGE_PATH", str(tmp_path / "store"))
    monkeypatch.setenv("MEDIA_BASE_URL", "https://media.example.test/media")
    Base.metadata.drop_all(bind=ENGINE)
    Base.metadata.create_all(bind=ENGINE)
    factory = sessionmaker(ENGINE, expire_on_commit=False)

    def test_db():
        with factory() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db_session, test_db)
    monkeypatch.setattr(video_tasks, "SESSION_LOCAL", factory)
    tenant, foreign = str(uuid4()), str(uuid4())
    with factory() as db:
        db.add_all([TenantOrm(id=tenant, name="Synthetic"), TenantOrm(id=foreign, name="Outside")])
        db.commit()
        image = tmp_path / "image.png"
        image.write_bytes(PNG)
        material = store_video_material(db, tenant, image)
        yield db, tenant, foreign, material, tmp_path


def destination(db, tenant, external=CHANNEL):
    row = ChannelOrm(id=str(uuid4()), tenant_id=tenant, platform="youtube", kind="destination",
                     status="connected", external_id=external, title="Synthetic YouTube")
    db.add(row)
    db.flush()
    db.add(ChannelCredentialOrm(id=str(uuid4()), tenant_id=tenant, channel_id=row.id,
        auth_type="oauth", encrypted_secret=encrypt_credential_secret(json.dumps(
            {"channel_id": external, "access_token": "fixture"})), status="active"))
    db.commit()
    return row


def bridge_for(db, source, channel, settings, owner=OWNER):
    bridge = BridgeOrm(id=str(uuid4()), tenant_id=source.tenant_id, source_channel_id=source.id,
        target_channel_id=channel.id, saas_user_id=owner, mode="live_sync", status="active", settings_json=settings)
    db.add(bridge)
    db.commit()
    return bridge


@pytest.fixture
def recovery_case(publication, monkeypatch, request):
    db, tenant, other, content_id, _ = publication
    monkeypatch.setenv("CORE_SERVICE_TOKEN", "synthetic-service-token")
    monkeypatch.setenv("POSTBRIDGE_APP_MODE", "saas")
    days, tz, visibility = getattr(request, "param", (2, "Asia/Novosibirsk", "public"))
    settings = {"video_delivery": {"format": "short", "title": f"Reviewed fixture {days}", "visibility": visibility,
                                    "contains_synthetic_media": True, "made_for_kids": False}}
    source = ChannelOrm(id=str(uuid4()), tenant_id=tenant, platform="postbridge", kind="source",
        status="connected", external_id=f"pb/{WORKSPACE}", title="Synthetic source")
    db.add(source)
    db.commit()
    old_channel = destination(db, tenant)
    old_bridge = bridge_for(db, source, old_channel, settings)
    current = datetime.now(UTC)
    due = (current + timedelta(days=days)).replace(second=0, microsecond=0)
    original_hash = publication_view(db, tenant, content_id)["snapshot_hash"]
    req = ApproveVideoPublication(expected_snapshot=original_hash, bridge_ids=[old_bridge.id],
        expected_bridges={old_bridge.id: fingerprint(settings)}, publish_at=due, timezone=tz)
    approval_view = approve_publication(db, tenant, content_id, req)
    approval = approval_for_content(db, content_id)
    old_target, = approval_view["targets"]
    old_destination = deepcopy(approval.snapshot["destinations"][old_channel.id])
    assert not claim_publication_target_pending(db, old_target["id"])
    payload = {
        "actor_user_id": OWNER, "workspace_id": WORKSPACE, "bridge_id": "unused",
        "expected_bridge_settings_hash": fingerprint(settings),
        "evidence": {
            "reference": "durable-fixture-receipt", "sha256": "a" * 64, "approval_id": approval.id,
            "plan_id": approval.publication_plan_id, "source_snapshot_hash": original_hash,
            "historical_bridge_id": old_bridge.id, "historical_bridge_settings_hash": fingerprint(settings),
            "historical_options_hash": fingerprint(old_destination["options"]),
            "historical_channel_id": old_channel.id, "source_channel_id": source.id,
            "historical_external_channel_id": CHANNEL, "historical_target_id": old_target["id"],
            "expected_schedule_version": 1, "publish_at": due.isoformat(), "timezone": tz,
            "last_pending_at": (current + timedelta(seconds=2)).isoformat(),
            "absent_at": (current + timedelta(seconds=3)).isoformat(), "disposition": "pending_without_attempt",
        },
    }
    purge_channel_data(db, old_channel)
    db.commit()
    new_channel = destination(db, tenant)
    new_bridge = bridge_for(db, source, new_channel, settings)
    payload["bridge_id"] = new_bridge.id
    monkeypatch.setattr(video_target_recovery, "now_utc", lambda: current + timedelta(seconds=4))

    def unexpected(*args, **kwargs):
        pytest.fail("Recovery performs no provider request or queue operation")

    monkeypatch.setattr("httpx.HTTPTransport.handle_request", unexpected)
    monkeypatch.setattr("postbridge.workers.video_publication_tasks.celery_app.send_task", unexpected)
    return db, tenant, other, content_id, payload, old_destination, due


def headers(tenant, key=KEY):
    return {"Authorization": "Bearer synthetic-service-token", "X-Tenant-Id": tenant, "Idempotency-Key": key}


@pytest.mark.parametrize("recovery_case", [(2, "Asia/Novosibirsk", "public"), (5, "Europe/Moscow", "unlisted")], indirect=True)
def test_restore_one_target_with_original_bridge_payload_and_readback(recovery_case):
    db, tenant, other, content_id, payload, historical, due = recovery_case
    path = f"/internal/service/videos/posts/{content_id}/publication/recovery"
    client = TestClient(app)
    assert client.post(f"/api/app/videos/posts/{content_id}/publication/recovery/preview", json=payload).status_code in {404, 405}
    assert client.post(path + "/preview", headers={"X-Tenant-Id": tenant}, json=payload).status_code == 401
    assert client.post(path + "/preview", headers=headers(other), json=payload).status_code == 404
    assert client.get(path, params={"actor_user_id": OWNER}, headers=headers(tenant)).status_code == 404

    view = client.post(path + "/preview", headers=headers(tenant), json=payload)
    assert view.status_code == 200 and view.headers["Cache-Control"] == "no-store", view.text
    assert db.scalar(select(func.count()).select_from(VideoTargetRecoveryOrm)) == 0
    payload["expected_recovery_digest"] = view.json()["recovery_digest"]
    db.rollback()
    clients = [TestClient(app), TestClient(app)]
    barrier = Barrier(2)

    def send(web):
        barrier.wait(10)
        return web.post(path, headers=headers(tenant), json=payload)

    with ThreadPoolExecutor(max_workers=2) as threads:
        answers = list(threads.map(send, clients))
    assert [answer.status_code for answer in answers] == [200, 200], [answer.text for answer in answers]
    receipt = answers[0].json()
    assert receipt == answers[1].json()
    assert receipt["state"] == "restored" and receipt["target_status"] == "pending"
    assert client.get(path, params={"actor_user_id": OWNER}, headers=headers(tenant)).json() == receipt
    assert client.get(path, params={"actor_user_id": "another-owner"}, headers=headers(tenant)).status_code == 404
    assert client.get(path, params={"actor_user_id": OWNER}, headers=headers(tenant, "different-key")).status_code == 404
    assert client.post(path, headers=headers(tenant, "different-key"), json=payload).status_code == 409

    db.expire_all()
    assert db.scalar(select(func.count()).select_from(VideoTargetRecoveryOrm)) == 1
    assert db.scalar(select(func.count()).select_from(PublicationPlanOrm)) == 1
    assert db.scalar(select(func.count()).select_from(VideoPublicationApprovalOrm)) == 1
    target, = db.scalars(select(PublicationTargetOrm)).all()
    assert target.id == receipt["target_id"] and target.publication_plan_id == receipt["plan_id"]
    assert target.scheduled_at == due and target.retry_count == 0
    assert db.get(VideoDeliveryStateOrm, target.id) is None
    rebuilt = approved_payload(db, target, db.get(ContentItemOrm, content_id), None, check_time=False)
    approval = db.get(VideoPublicationApprovalOrm, receipt["approval_id"])
    assert (rebuilt.video_title, rebuilt.text, rebuilt.visibility, rebuilt.media_url, rebuilt.publication_format) == (
        historical["options"]["title"], approval.snapshot["text"], historical["options"]["visibility"],
        approval.snapshot["output_url"], "short")
    assert rebuilt.made_for_kids is False and rebuilt.contains_synthetic_media is True
    assert approval.schedule_version == len(approval.schedule_history) == 1
    assert not claim_publication_target_pending(db, target.id)

    purge_channel_data(db, db.get(ChannelOrm, target.channel_id))
    db.commit()
    assert client.get(path, params={"actor_user_id": OWNER}, headers=headers(tenant)).json()["target_status"] == "missing"
    assert client.post(path, headers=headers(tenant), json=payload).json()["target_status"] == "missing"
    assert db.scalar(select(func.count()).select_from(PublicationTargetOrm)) == 0
    assert db.scalar(select(func.count()).select_from(VideoTargetRecoveryOrm)) == 1


@pytest.mark.parametrize("change", ["late", "content", "version", "tenant", "owner", "foreign_source", "wrong_identity",
                                         "stale_digest", "options_hash", "started", "unknown", "cancelled", "lost_evidence", "ambiguous", "revoked"])
def test_conflicting_recovery_preserves_original_plan(recovery_case, change, monkeypatch):
    db, tenant, other, content_id, payload, _, due = recovery_case
    proof = payload["evidence"]
    api_headers = headers(tenant)
    path = f"/internal/service/videos/posts/{content_id}/publication/recovery"
    client = TestClient(app)
    preview = client.post(path + "/preview", headers=api_headers, json=payload)
    assert preview.status_code == 200, preview.text
    payload["expected_recovery_digest"] = preview.json()["recovery_digest"]

    bridge = db.get(BridgeOrm, payload["bridge_id"])
    if change == "late":
        monkeypatch.setattr(video_target_recovery, "now_utc", lambda: due)
    elif change == "content":
        db.get(ContentItemOrm, content_id).body_markdown = "Changed approved draft"
    elif change == "version":
        db.get(VideoPublicationApprovalOrm, proof["approval_id"]).schedule_version = 2
    elif change == "tenant":
        api_headers = headers(other)
    elif change == "owner":
        payload["actor_user_id"] = "other-actor"
    elif change == "foreign_source":
        payload["workspace_id"] = "other-workspace"
    elif change == "wrong_identity":
        proof["historical_external_channel_id"] = "UC" + "B" * 22
    elif change == "stale_digest":
        payload["expected_recovery_digest"] = "0" * 64
    elif change == "options_hash":
        proof["historical_options_hash"] = "0" * 64
    elif change in {"started", "unknown", "cancelled", "lost_evidence"}:
        proof["disposition"] = change
    elif change == "ambiguous":
        destination(db, tenant)
    elif change == "revoked":
        credential = db.scalar(select(ChannelCredentialOrm).where(ChannelCredentialOrm.channel_id == bridge.target_channel_id))
        credential.status = "revoked"
    db.commit()

    rejected = client.post(path, headers=api_headers, json=payload)
    expected = 404 if change == "tenant" else 422 if change in {"started", "unknown", "cancelled", "lost_evidence"} else 409
    assert rejected.status_code == expected, rejected.text
    assert db.scalar(select(func.count()).select_from(VideoTargetRecoveryOrm)) == 0
    assert db.scalar(select(func.count()).select_from(PublicationTargetOrm)) == 0
    assert db.get(VideoPublicationApprovalOrm, proof["approval_id"]).snapshot["destinations"] == {}


@pytest.mark.parametrize("status", ["pending", "processing", "unknown", "published", "cancelled"])
def test_an_existing_target_never_yields_an_extra_destination(recovery_case, status):
    db, tenant, _, content_id, payload, _, due = recovery_case
    plan_id = payload["evidence"]["plan_id"]
    bridge = db.get(BridgeOrm, payload["bridge_id"])
    target = PublicationTargetOrm(id=str(uuid4()), tenant_id=tenant, publication_plan_id=plan_id,
        channel_id=bridge.target_channel_id, platform="youtube", status=status, scheduled_at=due)
    db.add(target)
    db.commit()
    path = f"/internal/service/videos/posts/{content_id}/publication/recovery/preview"
    rejected = TestClient(app).post(path, headers=headers(tenant), json=payload)
    assert rejected.status_code == 409, rejected.text
    assert db.scalar(select(func.count()).select_from(VideoTargetRecoveryOrm)) == 0
    assert db.scalar(select(PublicationTargetOrm.status)) == status


@pytest.mark.parametrize("change", ["grant_revoked", "bridge_owner_changed"])
def test_worker_does_not_send_a_restored_target_after_permission_loss(recovery_case, change, monkeypatch):
    from postbridge.services import video_delivery_time, video_publication

    db, tenant, _, content_id, payload, _, due = recovery_case
    path = f"/internal/service/videos/posts/{content_id}/publication/recovery"
    client = TestClient(app)
    preview = client.post(path + "/preview", headers=headers(tenant), json=payload)
    assert preview.status_code == 200, preview.text
    payload["expected_recovery_digest"] = preview.json()["recovery_digest"]
    result = client.post(path, headers=headers(tenant), json=payload)
    assert result.status_code == 200, result.text
    target = db.get(PublicationTargetOrm, result.json()["target_id"])
    if change == "grant_revoked":
        credential = db.scalar(select(ChannelCredentialOrm).where(ChannelCredentialOrm.channel_id == target.channel_id))
        credential.status = "revoked"
    else:
        db.get(BridgeOrm, payload["bridge_id"]).saas_user_id = "other-actor"
    db.commit()

    monkeypatch.setattr(video_delivery_time, "now_utc", lambda: due)
    monkeypatch.setattr(video_publication, "now_utc", lambda: due)
    calls = []

    class Publisher:
        def publish_video(self, *args, **kwargs):
            calls.append(args)

    with pytest.raises(ValidationError) as rejected:
        PublicationTargetExecutor(db, publisher=Publisher()).run(target.id)
    assert rejected.value.code == ("VIDEO_DESTINATION_UNAVAILABLE" if change == "grant_revoked" else "VIDEO_RECOVERY_CONFLICT")
    assert calls == []
