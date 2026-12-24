"""Exercise the durable Reel asset boundary on PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, update

from postbridge.db import SESSION_LOCAL, init_db
from postbridge.domain.errors import ValidationError
from postbridge.infrastructure.media_storage import managed_media_url
from postbridge.models.domain import (
    ChannelOrm, ContentItemOrm, MediaAssetOrm, PublicationMediaDerivativeOrm as Derivative,
    PublicationMediaLeaseOrm as Lease, PublicationTargetOrm, TenantOrm,
)
from postbridge.services.media_assets import delete_media_asset
from postbridge.services.postbridge_workspace_content import delete_postbridge_content_item
from postbridge.services.publication_delivery_state import begin_text_dispatch, mark_text_failure, write_text_delivery
from postbridge.services.publication_media_lifecycle import (
    can_serve_publication_media, cleanup_publication_media, finish_publication_media,
    reserve_and_store_publication_media,
)
from postbridge.services.publication_planning import create_content_with_plan_and_targets


@pytest.fixture
def prepared_source(monkeypatch):
    init_db()
    monkeypatch.setenv("MEDIA_STORAGE_TYPE", "s3")
    monkeypatch.setenv("MEDIA_BASE_URL", "https://fixture.invalid/core/media")
    tenant, channel, source = (str(uuid4()) for _ in range(3))
    key = f"synthetic/{source}.mp4"
    source_url = managed_media_url(source, key)
    with SESSION_LOCAL() as db:
        db.add(TenantOrm(id=tenant))
        db.flush()
        db.add_all([
            ChannelOrm(id=channel, tenant_id=tenant, kind="destination", platform="instagram",
                       title="Fixture", status="connected"),
            MediaAssetOrm(id=source, tenant_id=tenant, object_key=key, content_type="video/mp4", byte_size=10),
        ])
        db.commit()

    def queue():
        with SESSION_LOCAL() as db:
            result = create_content_with_plan_and_targets(
                db, tenant_id=tenant, channel_ids=[channel], source_type="postbridge",
                media_url=source_url, target_status="publishing",
            )
            target = result.publication_target_ids[0]
            attempt = uuid4().hex
            write_text_delivery(db, target, "not_sent", attempt_id=attempt)
            db.commit()
        return target, attempt, result.content_item_id

    return tenant, source, queue


def _reserve(tenant, source, target, attempt, materialize):
    with SESSION_LOCAL() as db:
        return reserve_and_store_publication_media(
            db, tenant_id=tenant, target_id=target, attempt_id=attempt, source_asset_id=source,
            digest="a" * 64, byte_size=10, materialize=materialize,
        )


def _dispatch(tenant, target, attempt, asset):
    with SESSION_LOCAL() as db:
        begin_text_dispatch(db, target, attempt, prepared_media=(tenant, asset))


def _serve(tenant, asset):
    with SESSION_LOCAL() as db:
        return can_serve_publication_media(db, tenant_id=tenant, asset_id=asset)


def test_one_key_and_one_blob_after_crash_followed_by_concurrent_reservations(prepared_source):
    tenant, source, queue = prepared_source
    first, first_attempt, _ = queue()
    second, second_attempt, _ = queue()
    blobs = set()
    puts = []

    def upload_then_crash(key):
        assert key not in blobs
        blobs.add(key)
        puts.append(key)
        raise RuntimeError("synthetic process failure after PUT")

    with pytest.raises(RuntimeError, match="after PUT"):
        _reserve(tenant, source, first, first_attempt, upload_then_crash)
    with SESSION_LOCAL() as db:
        row = db.scalar(select(Derivative).where(Derivative.tenant_id == tenant))
        assert row.state == "pending"
        asset_id = row.id
        assert db.get(MediaAssetOrm, asset_id) is None
    assert not _serve(tenant, asset_id)
    entered, allow = Event(), Event()

    def verify_existing(key):
        assert key in blobs
        entered.set()
        assert allow.wait(5)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(_reserve, tenant, source, first, first_attempt, verify_existing)
        assert entered.wait(5)
        b = pool.submit(_reserve, tenant, source, second, second_attempt, verify_existing)
        try:
            until = monotonic() + 3
            while monotonic() < until:
                with SESSION_LOCAL() as db:
                    if db.get(Lease, (second, second_attempt)) is not None:
                        locked = db.scalar(select(TenantOrm.id).where(TenantOrm.id == tenant)
                                           .with_for_update(nowait=True))
                        assert locked == tenant
                        break
                sleep(0.01)
            else:
                pytest.fail("A concurrent reservation could not commit during storage")
        finally:
            allow.set()
        assert a.result(timeout=5) == b.result(timeout=5)
    assert len(puts) == 1
    assert not _serve(tenant, asset_id)
    _dispatch(tenant, first, first_attempt, asset_id)
    assert _serve(tenant, asset_id)
    assert not _serve(str(uuid4()), asset_id)


def test_owner_deletion_and_unknown_hold_survive_target_cascade(prepared_source, monkeypatch):
    tenant, source, queue = prepared_source
    target, attempt, content = queue()
    prepared = _reserve(tenant, source, target, attempt, lambda _: None)
    _dispatch(tenant, target, attempt, prepared.asset_id)
    with pytest.raises(ValidationError) as error, SESSION_LOCAL() as db:
        delete_postbridge_content_item(db, row=db.get(ContentItemOrm, content))
    assert error.value.code == "VALIDATION_PUBLICATION_MEDIA_IN_USE"
    for asset in (source, prepared.asset_id):
        with pytest.raises(ValidationError) as error, SESSION_LOCAL() as db:
            delete_media_asset(db, tenant_id=tenant, media_asset_id=asset)
        assert error.value.code == "VALIDATION_PUBLICATION_MEDIA_IN_USE"

    err = ValidationError(code="TEST_PROVIDER_UNKNOWN", message="Fixture")
    with SESSION_LOCAL() as db:
        mark_text_failure(db, target, attempt, err, outcome="unknown", manages_prepared_media=True)
        assert db.get(PublicationTargetOrm, target).status == "unknown"
        db.execute(delete(PublicationTargetOrm).where(PublicationTargetOrm.id == target))
        db.commit()
        assert db.get(Lease, (target, attempt)).provider_started
    assert _serve(tenant, prepared.asset_id)
    deleted = []
    monkeypatch.setattr("postbridge.services.publication_media_lifecycle.delete_media_object", deleted.append)
    old = datetime.now(UTC) - timedelta(hours=26)
    with SESSION_LOCAL() as db:
        db.execute(update(Lease).where(Lease.derivative_id == prepared.asset_id).values(expires_at=old))
        db.execute(update(Derivative).where(Derivative.id == prepared.asset_id).values(touched_at=old))
        db.commit()
        assert not _serve(tenant, prepared.asset_id)
        assert cleanup_publication_media(db) == 1
        assert db.get(MediaAssetOrm, source) is not None
        assert db.get(Lease, (target, attempt)) is None
    assert deleted == [prepared.object_key]


def test_terminal_leases_are_independent_and_old_tombstone_cannot_delete_new_key(prepared_source, monkeypatch):
    tenant, source, queue = prepared_source
    first, first_attempt, _ = queue()
    second, second_attempt, _ = queue()
    initial = _reserve(tenant, source, first, first_attempt, lambda _: None)
    assert _reserve(tenant, source, second, second_attempt, lambda _: None) == initial
    _dispatch(tenant, first, first_attempt, initial.asset_id)
    _dispatch(tenant, second, second_attempt, initial.asset_id)
    with SESSION_LOCAL() as db:
        finish_publication_media(db, first, first_attempt, sent=True)
        db.commit()
    assert _serve(tenant, initial.asset_id)
    with SESSION_LOCAL() as db:
        finish_publication_media(db, second, second_attempt, terminal=True)
        db.commit()
        assert not _serve(tenant, initial.asset_id)
        delete_media_asset(db, tenant_id=tenant, media_asset_id=initial.asset_id)
        assert db.get(Derivative, initial.asset_id).state == "deleting"

    third, third_attempt, _ = queue()
    replacement = _reserve(tenant, source, third, third_attempt, lambda _: None)
    assert replacement.object_key != initial.object_key

    def fail_delete(key):
        assert key == initial.object_key
        raise RuntimeError("synthetic storage outage")

    monkeypatch.setattr("postbridge.services.publication_media_lifecycle.delete_media_object", fail_delete)
    with SESSION_LOCAL() as db:
        assert cleanup_publication_media(db) == 0
        assert db.get(Derivative, initial.asset_id).state == "deleting"
    deleted = []
    monkeypatch.setattr("postbridge.services.publication_media_lifecycle.delete_media_object", deleted.append)
    with SESSION_LOCAL() as db:
        assert cleanup_publication_media(db) == 1
        assert db.get(Derivative, initial.asset_id) is None
        assert db.get(MediaAssetOrm, replacement.asset_id) is not None
    assert deleted == [initial.object_key]
