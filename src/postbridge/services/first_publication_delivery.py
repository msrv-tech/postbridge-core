"""Enrol and read the first confirmed external delivery in a new tenant."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from postbridge.models.domain import FirstDeliveryObservationOrm, PublicationTargetOrm, TenantOrm

_OBSERVATION_TTL = timedelta(days=7)
_UNRESOLVED_OR_PUBLISHED = ("published", "publishing", "processing", "unknown")


def ensure_tenant(session: Session, tenant_id: str, *, name: str | None, observe_first_delivery: bool) -> dict[str, str]:
    # Only the transaction that creates the tenant can start complete observation. A concurrent
    # or legacy ensure wins by the same primary key and cannot be enrolled retroactively.
    created = session.scalar(
        insert(TenantOrm)
        .values(id=tenant_id, name=name)
        .on_conflict_do_nothing(index_elements=[TenantOrm.id])
        .returning(TenantOrm.id)
    )
    if created is None and name is not None:
        row = session.get(TenantOrm, tenant_id)
        if row is not None:
            row.name = name
            row.updated_at = datetime.now(UTC)
    result = {"tenant_id": tenant_id, "status": "ok"}
    if not observe_first_delivery:
        return result

    observation = FirstDeliveryObservationOrm
    if created is not None:
        started_at = session.scalar(select(func.statement_timestamp()))
        session.add(observation(
            tenant_id=tenant_id, started_at=started_at, expires_at=started_at + _OBSERVATION_TTL,
        ))
        active = True
    else:
        active = session.scalar(
            select(observation.tenant_id).where(
                observation.tenant_id == tenant_id, observation.expires_at > func.statement_timestamp(),
            )
        ) is not None
    return {**result, "first_delivery_observation": "active" if active else "unproven"}


def read_first_delivery(session: Session, tenant_id: str) -> dict[str, str]:
    observation = FirstDeliveryObservationOrm
    target = PublicationTargetOrm
    confirmed = func.first_delivery_is_confirmed(target.status, target.published_at, target.external_post_id)
    live_candidates = (
        select(target.id, target.created_at, target.published_at, confirmed.label("confirmed"))
        .where(
            target.tenant_id == tenant_id,
            ~target.is_batch_import,
            target.platform != "postbridge",
            target.status.in_(_UNRESOLVED_OR_PUBLISHED),
        )
        .cte("live_candidates")
    )
    live_first = (
        select(live_candidates.c.published_at).where(live_candidates.c.confirmed)
        .order_by(live_candidates.c.published_at, live_candidates.c.id)
        .limit(1).scalar_subquery()
    )
    live_unresolved = (
        select(func.min(live_candidates.c.created_at)).where(~live_candidates.c.confirmed).scalar_subquery()
    )
    # Reading live and archived evidence in the same statement also covers a concurrent deletion.
    result = session.execute(
        select(
            func.least(live_first, observation.deleted_confirmed_at),
            func.least(live_unresolved, observation.deleted_unresolved_since),
        ).where(observation.tenant_id == tenant_id, observation.expires_at > func.statement_timestamp())
    ).one_or_none()
    if result is None:
        return {"state": "unproven"}
    confirmed_at, unresolved_since = result
    if unresolved_since is not None and (confirmed_at is None or unresolved_since <= confirmed_at):
        return {"state": "pending"}
    if confirmed_at is None:
        return {"state": "absent"}
    return {"state": "confirmed", "confirmed_at": confirmed_at.astimezone(UTC).isoformat()}


def purge_first_delivery_observation(session: Session, tenant_id: str) -> None:
    session.execute(delete(FirstDeliveryObservationOrm).where(FirstDeliveryObservationOrm.tenant_id == tenant_id))


def purge_expired_first_delivery_observations(session: Session) -> int:
    result = session.execute(
        delete(FirstDeliveryObservationOrm).where(FirstDeliveryObservationOrm.expires_at <= func.statement_timestamp())
    )
    return result.rowcount
