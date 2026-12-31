"""Канонические сущности Core: tenant, каналы, контент, план, targets (architecture §3)."""

from __future__ import annotations

from datetime import datetime, UTC

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from postbridge.db import Base


class TenantOrm(Base):
    __tablename__ = "tenants"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    image_style_prompt: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class FirstDeliveryObservationOrm(Base):
    """Bounded witness that begins with the creation of a Core tenant."""

    __tablename__ = "first_delivery_observations"
    __table_args__ = (
        Index("ix_first_delivery_observations_expires_at", "expires_at"),
    )

    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    deleted_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_unresolved_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ChannelOrm(Base):
    __tablename__ = "channels"
    __table_args__ = (Index("ix_channels_tenant_id", "tenant_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    config_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    capabilities_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class ChannelCredentialOrm(Base):
    __tablename__ = "channel_credentials"
    __table_args__ = (Index("ix_channel_credentials_tenant_id", "tenant_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    channel_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("channels.id", ondelete="CASCADE"), nullable=False
    )
    auth_type: Mapped[str] = mapped_column(String(32), nullable=False)
    encrypted_secret: Mapped[str | None] = mapped_column(Text, nullable=True)
    refresh_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    meta_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class InstallationSecretOrm(Base):
    __tablename__ = "installation_secrets"
    __table_args__ = (
        UniqueConstraint("tenant_id", "category", name="uq_installation_secrets_tenant_category"),
        Index("ix_installation_secrets_tenant_id", "tenant_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="configured")
    encrypted_secret: Mapped[str | None] = mapped_column(Text, nullable=True)
    config_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class ContentItemOrm(Base):
    __tablename__ = "content_items"
    __table_args__ = (Index("ix_content_items_tenant_id", "tenant_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    author_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    body_markdown: Mapped[str | None] = mapped_column(Text, nullable=True)
    body_structured_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    media_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    media_urls: Mapped[list | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class ContentItemAiChatMessageOrm(Base):
    """История чата редактора с ИИ по посту (internal / SaaS BFF)."""

    __tablename__ = "content_item_ai_chat_messages"
    __table_args__ = (
        Index("ix_ciacm_tenant_content", "tenant_id", "content_item_id"),
        Index("ix_ciacm_tenant_content_created", "tenant_id", "content_item_id", "created_at"),
        CheckConstraint("role IN ('user','assistant','system')", name="ck_ciacm_role"),
        CheckConstraint(
            "kind IN ('message','action','result','error')",
            name="ck_ciacm_kind",
        ),
        CheckConstraint(
            "status IS NULL OR status IN ('pending','running','done','failed')",
            name="ck_ciacm_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    content_item_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("content_items.id", ondelete="CASCADE"), nullable=False
    )
    agent_run_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("agent_runs.id", ondelete="SET NULL"), nullable=True
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="message")
    status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class RenderVariantOrm(Base):
    __tablename__ = "render_variants"
    __table_args__ = (
        Index("ix_render_variants_tenant_id", "tenant_id"),
        Index("ix_render_variants_content_item_id", "content_item_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    content_item_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("content_items.id", ondelete="CASCADE"), nullable=False
    )
    channel_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("channels.id", ondelete="SET NULL"), nullable=True
    )
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    body_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    body_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    hashtags: Mapped[str | None] = mapped_column(Text, nullable=True)
    mentions: Mapped[str | None] = mapped_column(Text, nullable=True)
    link_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    warnings_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(String(32), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class PublicationPlanOrm(Base):
    __tablename__ = "publication_plans"
    __table_args__ = (
        Index("ix_publication_plans_tenant_id", "tenant_id"),
        Index("ix_publication_plans_content_item_id", "content_item_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    content_item_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("content_items.id", ondelete="CASCADE"), nullable=False
    )
    strategy: Mapped[str] = mapped_column(String(32), nullable=False)
    publish_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    timezone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class PublicationTargetOrm(Base):
    __tablename__ = "publication_targets"
    __table_args__ = (
        Index("ix_publication_targets_tenant_id", "tenant_id"),
        Index("ix_publication_targets_publication_plan_id", "publication_plan_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    publication_plan_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("publication_plans.id", ondelete="CASCADE"), nullable=False
    )
    channel_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("channels.id", ondelete="RESTRICT"), nullable=False
    )
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    render_variant_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("render_variants.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    external_post_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    external_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_batch_import: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class ReviewedPublicationOrm(Base):
    """Immutable admission receipt and selected bindings for an existing publication plan."""

    __tablename__ = "reviewed_publications"
    __table_args__ = (
        UniqueConstraint("tenant_id", "request_key", name="uq_reviewed_publications_tenant_key"),
    )

    publication_plan_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("publication_plans.id", ondelete="CASCADE"), primary_key=True
    )
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    request_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    receipt: Mapped[dict] = mapped_column(JSON, nullable=False)
    bindings: Mapped[dict] = mapped_column(JSON, nullable=False)


class VideoDeliveryStateOrm(Base):
    __tablename__ = "video_delivery_states"
    target_id: Mapped[str] = mapped_column(String(36), ForeignKey("publication_targets.id", ondelete="CASCADE"), primary_key=True)
    encrypted_state: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))


class MediaAssetOrm(Base):
    __tablename__ = "media_assets"
    __table_args__ = (
        CheckConstraint("byte_size >= 0", name="ck_media_assets_byte_size"),
        Index("ix_media_assets_tenant_id", "tenant_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    object_key: Mapped[str] = mapped_column(String(512), nullable=False)
    content_type: Mapped[str] = mapped_column(String(128), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class PublicationMediaDerivativeOrm(Base):
    """Object lifecycle survives removal of a post, target or source asset."""

    __tablename__ = "publication_media_derivatives"
    __table_args__ = (
        CheckConstraint("state IN ('pending', 'ready', 'deleting')", name="ck_pub_media_derivative_state"),
        Index("ux_pub_media_live_identity", "tenant_id", "source_asset_id", "digest", unique=True,
              postgresql_where=text("state <> 'deleting'")),
        Index("ix_pub_media_derivative_cleanup", "state", "touched_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), nullable=False)
    source_asset_id: Mapped[str] = mapped_column(String(36), nullable=False)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    object_key: Mapped[str] = mapped_column(String(512), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    touched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PublicationMediaLeaseOrm(Base):
    """One preparation or provider-fetch hold per fenced text attempt."""

    __tablename__ = "publication_media_leases"
    __table_args__ = (
        Index("ix_pub_media_lease_asset", "derivative_id", "expires_at"),
        Index("ix_pub_media_lease_content", "content_id", "expires_at"),
        Index("ix_pub_media_lease_expiry", "expires_at"),
    )

    target_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    attempt_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    derivative_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("publication_media_derivatives.id", ondelete="CASCADE"), nullable=False,
    )
    content_id: Mapped[str] = mapped_column(String(36), nullable=False)
    provider_started: Mapped[bool] = mapped_column(Boolean, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MediaGenerationJobOrm(Base):
    __tablename__ = "media_generation_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed')",
            name="ck_media_generation_jobs_status",
        ),
        CheckConstraint(
            "target IN ('cover', 'media')",
            name="ck_media_generation_jobs_target",
        ),
        Index("ix_media_generation_jobs_tenant_created", "tenant_id", "created_at"),
        Index("ix_media_generation_jobs_tenant_status", "tenant_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    requester_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    content_item_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("content_items.id", ondelete="SET NULL"), nullable=True
    )
    target: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    request_payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_asset_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    usage_tokens_charged: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    correlation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ContentMediaLinkOrm(Base):
    __tablename__ = "content_media_links"
    __table_args__ = (
        UniqueConstraint(
            "content_item_id",
            "media_asset_id",
            "role",
            name="uq_content_media_links_item_asset_role",
        ),
        Index("ix_content_media_links_tenant_id", "tenant_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    content_item_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("content_items.id", ondelete="CASCADE"), nullable=False
    )
    media_asset_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("media_assets.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="attachment")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class PublicationAnalyticsOrm(Base):
    __tablename__ = "publication_analytics"
    __table_args__ = (
        Index("ix_publication_analytics_next_attempt", "next_attempt_at"),
        Index("ix_publication_analytics_expires", "history_expires_at"),
    )

    target_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("publication_targets.id", ondelete="CASCADE"), primary_key=True
    )
    external_post_id: Mapped[str] = mapped_column(String(256), nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_id: Mapped[str | None] = mapped_column(String(36))
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    detail: Mapped[str | None] = mapped_column(String(48))
    history_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    history: Mapped[list] = mapped_column(JSON, nullable=False, default=list)


class ChannelAudienceOrm(Base):
    __tablename__ = "channel_audience_analytics"
    __table_args__ = (
        Index("ix_channel_audience_due", "next_attempt_at"),
        Index("ix_channel_audience_expires", "history_expires_at"),
    )

    channel_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("channels.id", ondelete="CASCADE"), primary_key=True
    )
    external_id: Mapped[str] = mapped_column(String(256), nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_id: Mapped[str | None] = mapped_column(String(36))
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    detail: Mapped[str | None] = mapped_column(String(48))
    history_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    history: Mapped[list] = mapped_column(JSON, nullable=False, default=list)


class BridgeOrm(Base):
    """Связь source_channel → target_channel (live_sync, migration), tenant-scoped."""

    __tablename__ = "bridges"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'paused', 'error')",
            name="ck_bridges_status",
        ),
        CheckConstraint(
            "mode IN ('live_sync', 'migration')",
            name="ck_bridges_mode",
        ),
        UniqueConstraint(
            "tenant_id",
            "saas_user_id",
            "source_channel_id",
            "target_channel_id",
            "mode",
            name="uq_bridges_tenant_user_src_tgt_mode",
        ),
        Index("ix_bridges_tenant_id", "tenant_id"),
        Index("ix_bridges_saas_user_id", "saas_user_id"),
        Index("ix_bridges_source_channel", "source_channel_id"),
        Index("ix_bridges_target_channel", "target_channel_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    saas_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    source_channel_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("channels.id", ondelete="CASCADE"), nullable=False
    )
    target_channel_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("channels.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    mode: Mapped[str] = mapped_column(String(32), nullable=False, default="live_sync")
    settings_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class RssFeedOrm(Base):
    """Метаданные RSS-ленты (источник = Core channel)."""

    __tablename__ = "rss_feeds"
    __table_args__ = (
        Index("ix_rss_feeds_tenant_id", "tenant_id"),
        Index("ix_rss_feeds_source_channel", "source_channel_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    source_channel_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("channels.id", ondelete="CASCADE"), nullable=False
    )
    secret_token: Mapped[str] = mapped_column(String(128), nullable=False)
    saas_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )


class AgentTaskOrm(Base):
    __tablename__ = "agent_tasks"
    __table_args__ = (
        CheckConstraint("mode IN ('post_copilot', 'topic_scout', 'video_autopilot')", name="ck_agent_tasks_mode"),
        CheckConstraint("status IN ('active', 'paused', 'archived')", name="ck_agent_tasks_status"),
        Index("ix_agent_tasks_tenant_id", "tenant_id"),
        Index("ix_agent_tasks_channel_id", "channel_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(36), ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    mode: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    goal_text: Mapped[str] = mapped_column(Text, nullable=False)
    editorial_instructions: Mapped[str | None] = mapped_column(Text, nullable=True)
    schedule_cron: Mapped[str | None] = mapped_column(String(128), nullable=True)
    timezone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    max_candidates_per_run: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    autonomy_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="draft_approval")
    provider_config_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("llm_provider_configs.id", ondelete="SET NULL"), nullable=True
    )
    model_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    content_item_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("content_items.id", ondelete="SET NULL"), nullable=True
    )
    task_config_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    material_source_backoff: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )


class AgentRunOrm(Base):
    __tablename__ = "agent_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed', 'awaiting_review', 'cancelled')",
            name="ck_agent_runs_status",
        ),
        CheckConstraint("trigger_type IN ('manual', 'scheduled', 'retry', 'api')", name="ck_agent_runs_trigger_type"),
        Index("ix_agent_runs_tenant_id", "tenant_id"),
        Index("ix_agent_runs_task_id", "agent_task_id"),
        Index("ix_agent_runs_status", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(36), ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    agent_task_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("agent_tasks.id", ondelete="SET NULL"), nullable=True
    )
    content_item_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("content_items.id", ondelete="SET NULL"), nullable=True
    )
    graph_name: Mapped[str] = mapped_column(String(64), nullable=False)
    trigger_type: Mapped[str] = mapped_column(String(16), nullable=False, default="api")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    user_request: Mapped[str | None] = mapped_column(Text, nullable=True)
    topic_definition: Mapped[str | None] = mapped_column(Text, nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    provider_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    token_usage_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    trace_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )


class AgentRunStepOrm(Base):
    __tablename__ = "agent_run_steps"
    __table_args__ = (
        Index("ix_agent_run_steps_run_id", "agent_run_id"),
        Index("ix_agent_run_steps_status", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    agent_run_id: Mapped[str] = mapped_column(String(36), ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    step_name: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    input_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))


class ChannelStyleProfileOrm(Base):
    __tablename__ = "channel_style_profiles"
    __table_args__ = (
        UniqueConstraint("tenant_id", "channel_id", name="uq_style_profiles_tenant_channel"),
        Index("ix_style_profiles_tenant_id", "tenant_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(36), ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="hybrid")
    profile_json: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )


class ContentCandidateOrm(Base):
    __tablename__ = "content_candidates"
    __table_args__ = (
        CheckConstraint(
            "status IN ('proposed', 'approved', 'rejected', 'converted', 'superseded')",
            name="ck_content_candidates_status",
        ),
        Index("ix_content_candidates_tenant_id", "tenant_id"),
        Index("ix_content_candidates_run_id", "agent_run_id"),
        Index("ix_content_candidates_channel_id", "channel_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    agent_run_id: Mapped[str] = mapped_column(String(36), ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(36), ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    content_item_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("content_items.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="proposed")
    topic: Mapped[str | None] = mapped_column(String(512), nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    headline: Mapped[str | None] = mapped_column(String(512), nullable=True)
    body_markdown: Mapped[str | None] = mapped_column(Text, nullable=True)
    why_now: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_bundle_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    scores_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    risk_flags_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    dedup_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    style_fit_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    draft_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )


class ContentSourceFingerprintOrm(Base):
    __tablename__ = "content_source_fingerprints"
    __table_args__ = (
        UniqueConstraint("tenant_id", "channel_id", "source_url_hash", name="uq_source_fingerprint_tenant_channel_url"),
        Index("ix_source_fingerprints_tenant_channel", "tenant_id", "channel_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(36), ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    source_url_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    canonical_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    source_title_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    semantic_fingerprint: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_content_item_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("content_items.id", ondelete="SET NULL"), nullable=True
    )
    candidate_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("content_candidates.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))


class ContentEmbeddingOrm(Base):
    __tablename__ = "content_embeddings"
    __table_args__ = (
        UniqueConstraint("tenant_id", "entity_type", "entity_id", name="uq_content_embeddings_entity"),
        Index("ix_content_embeddings_tenant_channel", "tenant_id", "channel_id"),
        Index("ix_content_embeddings_entity", "entity_type", "entity_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(36), ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(36), nullable=False)
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    vector_json: Mapped[str] = mapped_column(Text, nullable=False)
    text_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )


class AgentMemoryOrm(Base):
    __tablename__ = "agent_memories"
    __table_args__ = (
        Index("ix_agent_memories_tenant_channel", "tenant_id", "channel_id"),
        Index("ix_agent_memories_memory_type", "memory_type"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(36), ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    memory_type: Mapped[str] = mapped_column(String(64), nullable=False)
    memory_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    memory_json: Mapped[str] = mapped_column(Text, nullable=False)
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))


class LlmProviderConfigOrm(Base):
    __tablename__ = "llm_provider_configs"
    __table_args__ = (
        Index("ix_llm_provider_configs_tenant_id", "tenant_id"),
        Index("ix_llm_provider_configs_is_default", "is_default"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True)
    provider_type: Mapped[str] = mapped_column(String(64), nullable=False)
    label: Mapped[str] = mapped_column(String(128), nullable=False)
    base_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    api_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    capabilities_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    auth_config_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_default: Mapped[bool] = mapped_column(default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )


class AgentPolicyOrm(Base):
    __tablename__ = "agent_policies"
    __table_args__ = (
        UniqueConstraint("tenant_id", "channel_id", name="uq_agent_policies_tenant_channel"),
        Index("ix_agent_policies_tenant_id", "tenant_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    channel_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("channels.id", ondelete="CASCADE"), nullable=True)
    policy_json: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )


class AgentCheckpointOrm(Base):
    __tablename__ = "agent_checkpoints"
    __table_args__ = (
        UniqueConstraint("agent_run_id", "checkpoint_key", name="uq_agent_checkpoints_run_key"),
        Index("ix_agent_checkpoints_run_id", "agent_run_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    agent_run_id: Mapped[str] = mapped_column(String(36), ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    checkpoint_key: Mapped[str] = mapped_column(String(128), nullable=False)
    checkpoint_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))


class ReviewQueueItemOrm(Base):
    __tablename__ = "review_queue_items"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'expired', 'superseded')",
            name="ck_review_queue_items_status",
        ),
        Index("ix_review_queue_items_tenant_status", "tenant_id", "status"),
    )
    __mapper_args__ = {"confirm_deleted_rows": False}

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(36), ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    agent_run_id: Mapped[str] = mapped_column(String(36), ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False)
    candidate_id: Mapped[str] = mapped_column(String(36), ForeignKey("content_candidates.id", ondelete="CASCADE"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    review_payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    decision_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))


class VideoMaterialOrm(Base):
    __tablename__ = "video_materials"
    asset_id: Mapped[str] = mapped_column(String(36), ForeignKey("media_assets.id", ondelete="CASCADE"), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(180), nullable=False)
    folder: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    metadata_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))


class VideoProjectOrm(Base):
    """Tenant-owned video workspace; outputs belong to immutable input revisions."""
    __tablename__ = "video_projects"
    __table_args__ = (UniqueConstraint("tenant_id", "request_key", name="uq_video_project_request"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    brief: Mapped[str] = mapped_column(Text)
    request_key: Mapped[str] = mapped_column(String(64))
    current_version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))


class VideoRevisionOrm(Base):
    __tablename__ = "video_revisions"
    __table_args__ = (
        UniqueConstraint("project_id", "version", name="uq_video_revision_version"),
        UniqueConstraint("project_id", "request_key", name="uq_video_revision_request"),
        Index("uq_video_tenant_request", "tenant_id", "request_key", unique=True),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[str] = mapped_column(String(36), ForeignKey("video_projects.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    production_options: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    request_key: Mapped[str] = mapped_column(String(64))
    scenes: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))


class VideoProductionJobOrm(Base):
    __tablename__ = "video_production_jobs"
    __table_args__ = (
        UniqueConstraint("revision_id", name="uq_video_job_revision"),
        CheckConstraint("status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')", name="ck_video_job_status"),
        Index("ix_video_jobs_dispatch", "status", "lease_until"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    revision_id: Mapped[str] = mapped_column(String(36), ForeignKey("video_revisions.id", ondelete="CASCADE"))
    progress_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="queued")
    stage: Mapped[str] = mapped_column(String(32), default="queued")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    output_asset_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("media_assets.id"), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class VideoBatchOrm(Base):
    """Durable bounded production batches; each item uses ordinary video jobs."""
    __tablename__ = "video_batches"
    __table_args__ = (
        UniqueConstraint("tenant_id", "request_key", name="uq_video_batch_request"),
        CheckConstraint("status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')", name="ck_video_batch_status"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    request_key: Mapped[str] = mapped_column(String(64))
    request_hash: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="queued")
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_project_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("video_projects.id"), nullable=True)
    source_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    expected_project_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    policy_json: Mapped[dict] = mapped_column(JSON, default=dict)
    lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class VideoBatchItemOrm(Base):
    __tablename__ = "video_batch_items"
    __table_args__ = (UniqueConstraint("batch_id", "position", name="uq_video_batch_position"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(36), ForeignKey("video_batches.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer)
    payload_json: Mapped[dict] = mapped_column(JSON)
    result_json: Mapped[dict] = mapped_column(JSON, default=dict)
    project_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("video_projects.id"), nullable=True)
    revision_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("video_revisions.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="queued")
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)


class VideoSpeechAssetOrm(Base):
    """Verified generated PCM assets reusable within one tenant."""
    __tablename__ = "video_speech_assets"
    __table_args__ = (
        UniqueConstraint("tenant_id", "cache_key", name="uq_video_speech_cache"),
        CheckConstraint("sample_count > 0 AND sample_count <= 360000", name="ck_video_speech_samples"),
    )
    asset_id: Mapped[str] = mapped_column(String(36), ForeignKey("media_assets.id", ondelete="CASCADE"), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    cache_key: Mapped[str] = mapped_column(String(64))
    text_hash: Mapped[str] = mapped_column(String(64))
    sample_count: Mapped[int] = mapped_column(Integer)
    alignment_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))


class VideoPostDraftOrm(Base):
    """One editable Postbridge post prepared from a specific completed video revision."""
    __tablename__ = "video_post_drafts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    revision_id: Mapped[str] = mapped_column(String(36), ForeignKey("video_revisions.id", ondelete="CASCADE"), unique=True)
    content_item_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("content_items.id", ondelete="SET NULL"), unique=True)
    caption: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))


class VideoPublicationApprovalOrm(Base):
    """Immutable publication grant, bound to one prepared post and one delivery plan."""
    __tablename__ = "video_publication_approvals"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    post_draft_id: Mapped[str] = mapped_column(String(36), ForeignKey("video_post_drafts.id", ondelete="RESTRICT"), unique=True)
    publication_plan_id: Mapped[str] = mapped_column(String(36), ForeignKey("publication_plans.id", ondelete="RESTRICT"), unique=True)
    snapshot: Mapped[dict] = mapped_column(JSON)
    auto_agent_run_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("agent_runs.id", ondelete="RESTRICT"), nullable=True)
    initial_timing: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    schedule_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    schedule_history: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))


class VideoTargetRecoveryOrm(Base):
    """One recovery per original approval, with a receipt that survives channel deletion."""

    __tablename__ = "video_target_recoveries"
    approval_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("video_publication_approvals.id", ondelete="CASCADE"), primary_key=True
    )
    actor_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    receipt: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))


class VideoAgentExecutionOrm(Base):
    """A durable video-production intent belonging to an existing agent run."""
    __tablename__ = "video_agent_executions"
    __table_args__ = (UniqueConstraint("task_id", "occurrence_key", name="uq_video_agent_occurrence"),)
    id: Mapped[str] = mapped_column(String(36), ForeignKey("agent_runs.id", ondelete="CASCADE"), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    task_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("agent_tasks.id", ondelete="SET NULL"), index=True)
    occurrence_key: Mapped[str] = mapped_column(String(80))
    publication_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    input_snapshot: Mapped[dict] = mapped_column(JSON)
    project_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("video_projects.id", ondelete="SET NULL"), unique=True)
    batch_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("video_batches.id"), nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    notification_acknowledged: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))


class MaterialSelectionOrm(Base):
    __tablename__ = "material_selections"
    __table_args__ = (
        UniqueConstraint("source_task_id", "edition_key", name="uq_material_source_edition"),
        Index("ix_material_selections_source", "tenant_id", "source_task_id"),
    )

    id: Mapped[str] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False)
    source_task_id: Mapped[str] = mapped_column(ForeignKey("agent_tasks.id", ondelete="CASCADE"), nullable=False)
    edition_key: Mapped[str] = mapped_column(String(64), nullable=False)
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)


class MaterialSelectionUseOrm(Base):
    __tablename__ = "material_selection_uses"
    __table_args__ = (
        UniqueConstraint("task_id", "selection_id", name="uq_material_consumer_edition"),
    )

    run_id: Mapped[str] = mapped_column(ForeignKey("agent_runs.id", ondelete="CASCADE"), primary_key=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("agent_tasks.id", ondelete="CASCADE"), nullable=False)
    selection_id: Mapped[str] = mapped_column(ForeignKey("material_selections.id", ondelete="CASCADE"), nullable=False)
