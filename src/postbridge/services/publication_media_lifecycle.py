"""Reservations and provider fetch holds independent of content and target cascades."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import re
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import String, cast, delete, exists, or_, select, tuple_
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from postbridge.domain.errors import ValidationError
from postbridge.infrastructure.media_storage import delete_media_object, managed_media_url
from postbridge.models.domain import (
    ContentItemOrm,
    MediaAssetOrm,
    PublicationMediaDerivativeOrm as Derivative,
    PublicationMediaLeaseOrm as Lease,
    PublicationPlanOrm,
    PublicationTargetOrm,
    TenantOrm,
)

_PREPARATION_HOLD = timedelta(minutes=5)
_PROVIDER_HOLD = timedelta(hours=25)
_IDLE_RETENTION = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class PreparedPublicationMedia:
    asset_id: str
    object_key: str
    byte_size: int


def _unavailable():
    return ValidationError(
        code="VALIDATION_PUBLICATION_MEDIA_UNAVAILABLE",
        message="The prepared attachment or its publication claim is unavailable",
    )


def _busy():
    return ValidationError(
        code="VALIDATION_PUBLICATION_MEDIA_IN_USE",
        message="This media is held for an active publication. Retry deletion after delivery completes.",
    )


def _lock_tenant(session: Session, tenant_id: str) -> str | None:
    return session.scalar(select(TenantOrm.id).where(TenantOrm.id == tenant_id).with_for_update())


def reserve_and_store_publication_media(
    session: Session,
    *,
    tenant_id: str,
    target_id: str,
    attempt_id: str,
    source_asset_id: str,
    digest: str,
    byte_size: int,
    materialize: Callable[[str], None],
) -> PreparedPublicationMedia:
    """Commit a reservation before storage, serializing storage work on its row only."""
    from postbridge.services.publication_delivery_state import text_delivery_state

    if not re.fullmatch(r"[a-f0-9]{64}", digest) or not 0 < byte_size <= 300_000_000:
        raise _unavailable()
    engine = session.get_bind().engine
    with Session(engine) as reservation, reservation.begin():
        if _lock_tenant(reservation, tenant_id) is None:
            raise _unavailable()
        source = reservation.get(MediaAssetOrm, source_asset_id)
        target_and_content = reservation.execute(
            select(PublicationTargetOrm, ContentItemOrm)
            .join(PublicationPlanOrm, PublicationPlanOrm.id == PublicationTargetOrm.publication_plan_id)
            .join(ContentItemOrm, ContentItemOrm.id == PublicationPlanOrm.content_item_id)
            .where(
                PublicationTargetOrm.id == target_id, PublicationTargetOrm.tenant_id == tenant_id,
                PublicationTargetOrm.platform == "instagram", PublicationTargetOrm.status == "publishing",
                PublicationPlanOrm.tenant_id == tenant_id, ContentItemOrm.tenant_id == tenant_id,
            )
            .with_for_update(of=PublicationTargetOrm)
        ).one_or_none()
        state = text_delivery_state(reservation, target_id)
        if (source is None or source.tenant_id != tenant_id or source.content_type != "video/mp4"
                or target_and_content is None or state.get("attempt_id") != attempt_id
                or state.get("outcome") != "not_sent"):
            raise _unavailable()
        _, content = target_and_content
        if managed_media_url(source.id, source.object_key) not in _media_urls(content):
            raise _unavailable()
        row = reservation.scalar(select(Derivative).where(
            Derivative.tenant_id == tenant_id, Derivative.source_asset_id == source_asset_id,
            Derivative.digest == digest, Derivative.state != "deleting",
        ))
        now = datetime.now(UTC)
        if row is None:
            asset_id = str(uuid4())
            row = Derivative(
                id=asset_id, tenant_id=tenant_id, source_asset_id=source_asset_id, digest=digest,
                object_key=f"tenants/{tenant_id}/media/instagram-reel/{asset_id}.mp4",
                byte_size=byte_size, state="pending", touched_at=now,
            )
            reservation.add(row)
            reservation.flush()
        if row.byte_size != byte_size:
            raise _unavailable()
        lease = reservation.get(Lease, (target_id, attempt_id))
        if lease is None:
            reservation.add(Lease(
                target_id=target_id, attempt_id=attempt_id, derivative_id=row.id, content_id=content.id,
                provider_started=False, expires_at=now + _PREPARATION_HOLD,
            ))
        elif lease.derivative_id != row.id or lease.provider_started or lease.expires_at <= now:
            raise _unavailable()
        info = PreparedPublicationMedia(row.id, row.object_key, row.byte_size)

    with Session(engine) as storage, storage.begin():
        # FOR NO KEY UPDATE lets a second reservation attach its FK without taking the tenant
        # lock across the storage transfer. Other transfers for this derivative serialize.
        row = storage.scalar(select(Derivative).where(Derivative.id == info.asset_id)
                             .with_for_update(key_share=True))
        lease = storage.get(Lease, (target_id, attempt_id))
        if row is None or row.state == "deleting" or lease is None or lease.expires_at <= datetime.now(UTC):
            raise _unavailable()
        asset = storage.get(MediaAssetOrm, row.id)
        if asset is not None and (asset.tenant_id, asset.object_key, asset.byte_size, asset.content_type) != (
            tenant_id, row.object_key, row.byte_size, "video/mp4",
        ):
            raise _unavailable()
        if row.state == "ready" and asset is None:
            raise _unavailable()
        # A pending reservation can already have an object from a crashed writer.
        # The adapter verifies its immutable bytes before reusing or uploading.
        materialize(row.object_key)
        if lease.expires_at <= datetime.now(UTC):
            raise _unavailable()
        if asset is None:
            storage.add(MediaAssetOrm(
                id=row.id, tenant_id=tenant_id, object_key=row.object_key,
                byte_size=row.byte_size, content_type="video/mp4",
            ))
        row.state = "ready"
        row.touched_at = datetime.now(UTC)
    return info


def lock_publication_media_scope(session: Session, tenant_id: str):
    if _lock_tenant(session, tenant_id) is None:
        raise _unavailable()


def start_provider_media_lease(
    session: Session, *, tenant_id: str, target_id: str, attempt_id: str, asset_id: str,
) -> None:
    row = session.get(Derivative, asset_id)
    lease = session.get(Lease, (target_id, attempt_id))
    now = datetime.now(UTC)
    if (row is None or row.tenant_id != tenant_id or row.state != "ready"
            or lease is None or lease.derivative_id != asset_id or lease.provider_started or lease.expires_at <= now):
        raise _unavailable()
    lease.provider_started = True
    lease.expires_at = now + _PROVIDER_HOLD


def is_terminal_media_container(proof: object) -> bool:
    return proof is True


def finish_publication_media(
    session: Session, target_id: str, attempt_id: str, *, sent: bool = False, terminal: object = None,
) -> None:
    query = delete(Lease).where(Lease.target_id == target_id, Lease.attempt_id == attempt_id)
    if not sent and not is_terminal_media_container(terminal):
        query = query.where(~Lease.provider_started)
    session.execute(query)


def can_serve_publication_media(session: Session, *, tenant_id: str, asset_id: str) -> bool:
    return bool(session.scalar(select(exists().where(
        Derivative.id == asset_id, Derivative.tenant_id == tenant_id, Derivative.state == "ready",
        Lease.derivative_id == Derivative.id, Lease.provider_started, Lease.expires_at > datetime.now(UTC),
    ))))


def _active_leases(tenant_id: str):
    return (
        select(Derivative, Lease)
        .join(Lease, Lease.derivative_id == Derivative.id)
        .where(Derivative.tenant_id == tenant_id, Lease.expires_at > datetime.now(UTC))
    )


def _media_urls(content: ContentItemOrm) -> set[str]:
    return {url for url in (content.media_url, *(content.media_urls or [])) if isinstance(url, str)}


def assert_publication_content_deletable(session: Session, content: ContentItemOrm) -> None:
    _lock_tenant(session, content.tenant_id)
    urls = _media_urls(content)
    for row, lease in session.execute(_active_leases(content.tenant_id)):
        if lease.content_id == content.id:
            raise _busy()
        source = session.get(MediaAssetOrm, row.source_asset_id)
        if source is not None and source.tenant_id == content.tenant_id:
            if managed_media_url(source.id, source.object_key) in urls:
                raise _busy()


def assert_publication_asset_deletable(session: Session, tenant_id: str, asset_id: str) -> None:
    # The media-delete service already holds the tenant lock.
    if session.execute(
        _active_leases(tenant_id).where(or_(Derivative.id == asset_id, Derivative.source_asset_id == asset_id)).limit(1)
    ).first() is not None:
        raise _busy()


def tombstone_publication_asset(session: Session, asset: MediaAssetOrm) -> bool:
    """The owner path uses the same generation-preserving removal as cleanup."""
    try:
        row = session.scalar(select(Derivative).where(
            Derivative.id == asset.id, Derivative.tenant_id == asset.tenant_id,
        ).with_for_update(nowait=True))
    except OperationalError as error:
        if getattr(error.orig, "pgcode", None) == "55P03":
            raise _busy() from None
        raise
    if row is None:
        return False
    if _asset_is_referenced(session, asset):
        raise _busy()
    row.state = "deleting"
    session.delete(asset)
    return True


def _asset_is_referenced(session: Session, asset: MediaAssetOrm) -> bool:
    url = managed_media_url(asset.id, asset.object_key)
    return bool(session.scalar(select(exists().where(
        ContentItemOrm.tenant_id == asset.tenant_id,
        or_(ContentItemOrm.media_url == url, cast(ContentItemOrm.media_urls, String).contains(url),
            ContentItemOrm.body_structured_json.contains(url), ContentItemOrm.body_markdown.contains(url)),
    ))))


def cleanup_publication_media(session: Session, *, limit: int = 20) -> int:
    """Retire idle objects before physical removal; resume any committed tombstone."""
    engine = session.get_bind().engine
    now = datetime.now(UTC)
    with Session(engine) as scan, scan.begin():
        expired = (
            select(Lease.target_id, Lease.attempt_id)
            .where(Lease.expires_at <= now).order_by(Lease.expires_at).limit(500)
            .with_for_update(skip_locked=True)
        )
        scan.execute(delete(Lease).where(
            Lease.expires_at <= now, tuple_(Lease.target_id, Lease.attempt_id).in_(expired),
        ))
        work = scan.execute(
            select(Derivative.id, Derivative.tenant_id)
            .outerjoin(TenantOrm, TenantOrm.id == Derivative.tenant_id)
            .where(or_(
                Derivative.state == "deleting",
                TenantOrm.id.is_(None),
                (Derivative.touched_at <= now - _IDLE_RETENTION) & ~exists().where(
                    Lease.derivative_id == Derivative.id, Lease.expires_at > now,
                ),
            ))
            .order_by(Derivative.touched_at, Derivative.id).limit(limit)
        ).all()
    removed = 0
    for asset_id, tenant_id in work:
        with Session(engine) as retire, retire.begin():
            tenant_exists = _lock_tenant(retire, tenant_id) is not None
            row = retire.scalar(select(Derivative).where(Derivative.id == asset_id)
                                .with_for_update(skip_locked=True))
            if row is None:
                continue
            if row.state != "deleting":
                if tenant_exists and row.touched_at > datetime.now(UTC) - _IDLE_RETENTION:
                    continue
                if tenant_exists and retire.scalar(select(exists().where(
                    Lease.derivative_id == row.id, Lease.expires_at > datetime.now(UTC),
                ))):
                    continue
                asset = retire.get(MediaAssetOrm, row.id)
                if asset is not None:
                    if _asset_is_referenced(retire, asset):
                        row.touched_at = datetime.now(UTC)
                        continue
                    retire.delete(asset)
                row.state = "deleting"
        with Session(engine) as storage, storage.begin():
            row = storage.scalar(select(Derivative).where(
                Derivative.id == asset_id, Derivative.state == "deleting",
            ).with_for_update(skip_locked=True))
            if row is None:
                continue
            try:
                delete_media_object(row.object_key)
            except (OSError, RuntimeError, BotoCoreError, ClientError):
                # The durable tombstone remains for the next sweep.
                continue
            storage.delete(row)
            removed += 1
    return removed
