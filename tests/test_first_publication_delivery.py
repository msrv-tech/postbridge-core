"""Verify retained evidence on the real Core schema and service/executor paths."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from uuid import uuid4

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from postbridge.api.main import app
from postbridge.db import PublicationStatusEventOutboxOrm, RssFeedItemOrm, get_db_session
from postbridge.domain.errors import InternalError
from postbridge.integrations.rss.publisher import RSSPublisher
from postbridge.models.domain import (
    ChannelOrm,
    ContentItemOrm,
    FirstDeliveryObservationOrm,
    PublicationPlanOrm,
    PublicationTargetOrm,
    RssFeedOrm,
    TenantOrm,
)
from postbridge.services.first_publication_delivery import (
    ensure_tenant, purge_expired_first_delivery_observations, read_first_delivery,
)
from postbridge.services.publication_planning import create_content_with_plan_and_targets
from postbridge.services.publication_target_executor import PublicationTargetExecutor
from tests.test_migration_chain import migration_database  # noqa: F401

READ = "/internal/service/publication-deliveries/first"
ENSURE = "/internal/service/tenants/ensure"


@pytest.fixture
def service(migration_database):
    config, engine = migration_database
    command.upgrade(config, "head")

    def get_test_db():
        with Session(engine, autoflush=False) as session:
            yield session

    app.dependency_overrides[get_db_session] = get_test_db
    try:
        yield TestClient(app), engine
    finally:
        app.dependency_overrides.pop(get_db_session)


def _headers(tenant):
    return {"Authorization": "Bearer svc-test-secret", "X-Tenant-Id": tenant}


def _ensure(client, tenant, *, observe=True):
    body = {"name": "Fixture"}
    if observe:
        body["observe_first_delivery"] = True
    response = client.post(ENSURE, json=body, headers=_headers(tenant))
    assert response.status_code == 200, response.text
    return response.json()


def _read(client, tenant):
    response = client.get(READ, headers=_headers(tenant))
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()


def _delete_content(client, tenant, content_id):
    response = client.delete(f"/internal/service/content-items/postbridge/{content_id}", headers=_headers(tenant))
    assert response.status_code == 204, response.text


def _target(engine, tenant, *, batch=False, platform="max", source_type="postbridge"):
    channel_id = str(uuid4())
    with Session(engine) as session:
        session.add(ChannelOrm(
            id=channel_id, tenant_id=tenant, platform=platform, kind="destination",
            title="Fixture destination", status="connected", external_id="chat-1",
        ))
        session.flush()
        result = create_content_with_plan_and_targets(
            session, tenant_id=tenant, channel_ids=[channel_id], source_type=source_type,
            body_markdown="Synthetic text", is_batch_import=batch,
        )
        session.commit()
        return result.content_item_id, result.publication_target_ids[0]


class _Publisher:
    def __init__(self, *, entered=None, release=None, fail=False):
        self.entered, self.release, self.fail = entered, release, fail
        self.calls = 0

    def publish_post(self, target_channel, post, credentials=None):
        self.calls += 1
        if self.entered is not None:
            self.entered.set()
            assert self.release.wait(timeout=10)
        if self.fail:
            raise TimeoutError("Lost provider acknowledgement")
        return "external-publisher-receipt"


def _publish(engine, target_id, publisher):
    with Session(engine, autoflush=False) as session:
        return PublicationTargetExecutor(session=session, publisher=publisher).run(target_id)


def _confirmed_at(engine, target_id):
    with Session(engine) as session:
        target = session.get(PublicationTargetOrm, target_id)
        assert target.status == "published" and target.external_post_id
        return target.published_at.astimezone(UTC).isoformat()


def test_enrolment_only_at_creation_is_scoped_idempotent_and_expires(service, monkeypatch):
    client, engine = service
    tenant, legacy, other = (str(uuid4()) for _ in range(3))
    assert _ensure(client, legacy, observe=False) == {"tenant_id": legacy, "status": "ok"}
    assert _ensure(client, legacy)["first_delivery_observation"] == "unproven"
    assert _read(client, legacy) == {"state": "unproven"}
    assert _read(client, other) == {"state": "unproven"}

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: _ensure(client, tenant), range(2)))
    assert all(result["first_delivery_observation"] == "active" for result in results)
    assert _read(client, tenant) == {"state": "absent"}
    assert _read(client, other) == {"state": "unproven"}
    with Session(engine) as session:
        observed = session.get(FirstDeliveryObservationOrm, tenant)
        original_start = observed.started_at
        assert observed.expires_at - original_start == timedelta(days=7)
    assert _ensure(client, tenant)["first_delivery_observation"] == "active"

    with Session(engine) as session:
        observed = session.get(FirstDeliveryObservationOrm, tenant)
        assert observed.started_at == original_start
        observed.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
        assert _read(client, tenant) == {"state": "unproven"}
        assert purge_expired_first_delivery_observations(session) == 1
        session.commit()
    assert _ensure(client, tenant)["first_delivery_observation"] == "unproven"

    invalid = {"Authorization": "Bearer wrong", "X-Tenant-Id": tenant}
    assert client.get(READ, headers=invalid).status_code == 403
    assert client.delete(READ, headers=invalid).status_code == 403
    monkeypatch.delenv("CORE_SERVICE_TOKEN")
    assert client.get(READ, headers=_headers(tenant)).status_code == 403
    new_tenant = str(uuid4())
    assert client.post(ENSURE, json={"observe_first_delivery": True}, headers=_headers(new_tenant)).status_code == 403
    assert client.post(ENSURE, json={}, headers=_headers(new_tenant)).status_code == 200


def test_confirmed_receipt_survives_delete_and_revocation_never_reenrols(service):
    client, engine = service
    tenant, foreign = str(uuid4()), str(uuid4())
    _ensure(client, tenant)
    _ensure(client, foreign)
    content_id, target_id = _target(engine, tenant)
    publisher = _Publisher()
    assert _publish(engine, target_id, publisher) == 1
    assert _publish(engine, target_id, publisher) == 0
    assert publisher.calls == 1
    receipt = {"state": "confirmed", "confirmed_at": _confirmed_at(engine, target_id)}
    assert _read(client, tenant) == receipt
    assert _read(client, foreign) == {"state": "absent"}
    _delete_content(client, tenant, content_id)
    with Session(engine) as session:
        assert session.get(PublicationTargetOrm, target_id) is None
        assert session.scalar(
            select(func.count()).select_from(PublicationStatusEventOutboxOrm)
            .where(PublicationStatusEventOutboxOrm.publication_target_id == target_id)
        ) == 0
    assert _read(client, tenant) == receipt

    for _ in range(2):
        response = client.delete(READ, headers=_headers(tenant))
        assert response.status_code == 204
        assert response.headers["Cache-Control"] == "no-store"
    assert _read(client, tenant) == {"state": "unproven"}
    assert _ensure(client, tenant)["first_delivery_observation"] == "unproven"

    _, foreign_target = _target(engine, foreign)
    assert _publish(engine, foreign_target, _Publisher()) == 1
    with Session(engine) as session:
        session.execute(delete(TenantOrm).where(TenantOrm.id == foreign))
        session.commit()
        assert session.get(FirstDeliveryObservationOrm, foreign) is None
    assert _read(client, foreign) == {"state": "unproven"}


def test_unknown_survives_delete_and_ignores_later_confirmations(service):
    client, engine = service
    tenant = str(uuid4())
    _ensure(client, tenant)
    early_content, early = _target(engine, tenant)
    failed = _Publisher(fail=True)
    with pytest.raises(InternalError):
        _publish(engine, early, failed)
    assert failed.calls == 1
    assert _read(client, tenant) == {"state": "pending"}
    _delete_content(client, tenant, early_content)
    _, late = _target(engine, tenant)
    assert _publish(engine, late, _Publisher()) == 1
    assert _read(client, tenant) == {"state": "pending"}
    assert failed.calls == 1


def test_concurrent_targets_and_unordered_outbox_do_not_change_first(service):
    client, engine = service
    tenant = str(uuid4())
    _ensure(client, tenant)
    slow_content, slow = _target(engine, tenant)
    fast_content, fast = _target(engine, tenant)
    entered, release = Event(), Event()
    slow_publisher = _Publisher(entered=entered, release=release)
    with ThreadPoolExecutor(max_workers=2) as pool:
        slow_run = pool.submit(_publish, engine, slow, slow_publisher)
        try:
            assert entered.wait(timeout=10)
            assert pool.submit(_publish, engine, fast, _Publisher()).result(timeout=10) == 1
            assert _read(client, tenant) == {"state": "pending"}
        finally:
            release.set()
        assert slow_run.result(timeout=10) == 1

    with Session(engine) as session:
        assert _confirmed_at(engine, fast) < _confirmed_at(engine, slow)
        # Delivery order of the webhook is intentionally opposite to provider receipts.
        for target in (slow, fast):
            session.execute(update(PublicationStatusEventOutboxOrm)
                            .where(PublicationStatusEventOutboxOrm.publication_target_id == target)
                            .values(status="sent"))
            session.commit()
    first = {"state": "confirmed", "confirmed_at": _confirmed_at(engine, fast)}
    assert _read(client, tenant) == first
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda content: _delete_content(client, tenant, content), (slow_content, fast_content)))
    assert _read(client, tenant) == first


def test_imports_non_delivery_states_and_partial_ack_do_not_count(service):
    client, engine = service
    tenant = str(uuid4())
    _ensure(client, tenant)
    batch_content, batch = _target(engine, tenant, batch=True, source_type="imported")
    assert _publish(engine, batch, _Publisher()) == 1
    assert _read(client, tenant) == {"state": "absent"}
    with Session(engine) as session:
        session.execute(delete(ContentItemOrm).where(ContentItemOrm.id == batch_content))
        session.commit()

    for status in ("pending", "failed", "cancelled", "expired"):
        content_id, target_id = _target(engine, tenant)
        with Session(engine) as session:
            session.execute(update(PublicationTargetOrm).where(PublicationTargetOrm.id == target_id).values(status=status))
            session.commit()
        _delete_content(client, tenant, content_id)
    assert _read(client, tenant) == {"state": "absent"}

    _, bridge = _target(engine, tenant, source_type="imported")
    assert _publish(engine, bridge, _Publisher()) == 1
    assert _read(client, tenant) == {"state": "confirmed", "confirmed_at": _confirmed_at(engine, bridge)}

    partial_tenant = str(uuid4())
    _ensure(client, partial_tenant)
    content_id, partial = _target(engine, partial_tenant)
    with Session(engine) as session:
        session.execute(update(PublicationTargetOrm).where(PublicationTargetOrm.id == partial)
                        .values(status="publishing", external_post_id="partial-ack"))
        session.commit()
    assert _read(client, partial_tenant) == {"state": "pending"}
    _delete_content(client, partial_tenant, content_id)
    assert _read(client, partial_tenant) == {"state": "pending"}


def test_managed_rss_counts_only_after_exact_item_and_target_commit(service, monkeypatch):
    client, engine = service
    tenant = str(uuid4())
    _ensure(client, tenant)
    content_id, target_id = _target(engine, tenant, platform="rss")
    with Session(engine) as session:
        target = session.get(PublicationTargetOrm, target_id)
        channel_id = target.channel_id
        feed_id = session.get(ChannelOrm, channel_id).external_id
        # The cohort began more than 24h ago, with the original fixed seven-day expiry.
        observed = session.get(FirstDeliveryObservationOrm, tenant)
        observed.started_at -= timedelta(hours=25)
        observed.expires_at -= timedelta(hours=25)
        session.commit()
    response = client.post(
        "/internal/service/rss-feeds",
        json={"id": feed_id, "source_channel_id": channel_id},
        headers=_headers(tenant),
    )
    assert response.status_code == 200
    assert _read(client, tenant) == {"state": "absent"}
    with Session(engine) as session:
        assert session.get(RssFeedOrm, feed_id).tenant_id == tenant
        assert session.scalar(select(RssFeedItemOrm.id).where(RssFeedItemOrm.feed_id == feed_id)) is None

    monkeypatch.setattr("postbridge.integrations.rss.publisher.SESSION_LOCAL", sessionmaker(engine))
    publisher = RSSPublisher()
    assert _publish(engine, target_id, publisher) == 1
    assert _publish(engine, target_id, publisher) == 0
    with Session(engine) as session:
        target = session.get(PublicationTargetOrm, target_id)
        assert target.status == "published" and target.external_post_id == content_id
        assert session.scalar(
            select(func.count()).select_from(RssFeedItemOrm)
            .where(RssFeedItemOrm.feed_id == feed_id, RssFeedItemOrm.source_post_id == target.external_post_id)
        ) == 1
    confirmed = {"state": "confirmed", "confirmed_at": _confirmed_at(engine, target_id)}
    assert _read(client, tenant) == confirmed
    _delete_content(client, tenant, content_id)
    with Session(engine) as session:
        assert session.scalar(select(RssFeedItemOrm.id).where(RssFeedItemOrm.feed_id == feed_id)) is None
    assert _read(client, tenant) == confirmed


def test_ordinary_dispatch_does_not_depend_on_the_observation_store(service):
    client, engine = service
    tenant = str(uuid4())
    _ensure(client, tenant)
    _, target_id = _target(engine, tenant)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE first_delivery_observations"))
    assert _publish(engine, target_id, _Publisher()) == 1
    assert _confirmed_at(engine, target_id)


def test_legacy_migration_and_downgrade_leave_old_delivery_unobserved(migration_database):
    config, engine = migration_database
    previous = "20261223_material_source_pause"
    command.upgrade(config, previous)
    tenant, channel, content, plan, target = (str(uuid4()) for _ in range(5))
    with Session(engine) as session:
        # Reconstruct the prior schema masked by the current metadata baseline.
        session.execute(text("DROP TABLE first_delivery_observations"))
        session.execute(text("ALTER TABLE publication_targets DROP COLUMN is_batch_import"))
        session.add(TenantOrm(id=tenant))
        session.flush()
        session.add_all([
            ChannelOrm(id=channel, tenant_id=tenant, platform="max", kind="destination",
                       title="Old channel", status="connected"),
            ContentItemOrm(id=content, tenant_id=tenant, source_type="postbridge", status="published"),
        ])
        session.flush()
        session.add(PublicationPlanOrm(
            id=plan, tenant_id=tenant, content_item_id=content, strategy="immediate", status="scheduled",
        ))
        session.flush()
        session.execute(text("""
            INSERT INTO publication_targets
                (id, tenant_id, publication_plan_id, channel_id, platform, status,
                 published_at, external_post_id, retry_count, created_at, updated_at)
            VALUES (:target, :tenant, :plan, :channel, 'max', 'published',
                    statement_timestamp(), 'old-receipt', 0, statement_timestamp(), statement_timestamp())
        """), {"target": target, "tenant": tenant, "plan": plan, "channel": channel})
        session.commit()
    command.upgrade(config, "head")
    with Session(engine) as session:
        assert read_first_delivery(session, tenant) == {"state": "unproven"}
        assert ensure_tenant(
            session, tenant, name=None, observe_first_delivery=True,
        )["first_delivery_observation"] == "unproven"
        assert session.get(PublicationTargetOrm, target).external_post_id == "old-receipt"
    command.downgrade(config, previous)
    with engine.connect() as connection:
        assert connection.scalar(
            text("SELECT external_post_id FROM publication_targets WHERE id = :id"), {"id": target},
        ) == "old-receipt"
        assert connection.scalar(text("SELECT to_regclass('first_delivery_observations')")) is None
