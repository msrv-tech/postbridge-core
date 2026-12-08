"""A durable buffer of verified releases bound to existing agent schedules."""

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, JSON, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from postbridge.db import Base


class ReadyReleaseBufferOrm(Base):
    __tablename__ = "ready_release_buffers"

    task_id: Mapped[str] = mapped_column(ForeignKey("agent_tasks.id", ondelete="CASCADE"), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    channel_id: Mapped[str] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    settings: Mapped[dict] = mapped_column(JSON, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    policy_epoch: Mapped[str] = mapped_column(String(36), default=lambda: str(uuid4()), nullable=False)
    next_refill_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    last_shortage: Mapped[dict | None] = mapped_column(JSON)
    material_refill: Mapped[dict | None] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))


class ReadyReleaseOrm(Base):
    __tablename__ = "ready_releases"
    __table_args__ = (
        UniqueConstraint("task_id", "material_fingerprint", name="uq_ready_release_task_material"),
        UniqueConstraint("task_id", "slot_at", name="uq_ready_release_task_slot"),
        Index("ix_ready_releases_task_state", "task_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("ready_release_buffers.task_id", ondelete="CASCADE"), nullable=False)
    policy_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    material_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    material: Mapped[dict] = mapped_column(JSON, nullable=False)
    issue: Mapped[dict | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    slot_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    slot_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_admission_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))


class ReadyReleaseOutcomeOrm(Base):
    """The stable occurrence receipt, even when there was no release to claim."""

    __tablename__ = "ready_release_outcomes"
    __table_args__ = (
        UniqueConstraint("task_id", "slot_at", name="uq_ready_release_outcome_slot"),
        Index("ix_ready_release_outcome_next", "next_check_at"),
        Index("ix_ready_release_outcome_release", "release_id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    task_id: Mapped[str] = mapped_column(ForeignKey("agent_tasks.id", ondelete="CASCADE"), nullable=False)
    release_id: Mapped[str | None] = mapped_column(String(36))
    slot_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    evidence: Mapped[dict] = mapped_column(JSON, nullable=False)
    notice_state: Mapped[str | None] = mapped_column(String(32))
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
