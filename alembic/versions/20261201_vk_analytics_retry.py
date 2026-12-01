"""Requeue VK receipts skipped by the old channel identifier handling."""

import sqlalchemy as sa
from alembic import op

revision = "20261201_vk_analytics_retry"
down_revision = "20261127_publication_analytics"
branch_labels = None
depends_on = None


def upgrade():
    # Only the updated worker claims a pending VK row without a scheduled time.
    op.execute(sa.text("""
        UPDATE publication_analytics
        SET status = 'pending', detail = NULL, next_attempt_at = NULL
        WHERE status = 'unavailable' AND detail = 'post_not_accessible' AND claim_id IS NULL
          AND EXISTS (
              SELECT 1
              FROM publication_targets AS target
              JOIN channels AS channel
                ON channel.id = target.channel_id
               AND channel.tenant_id = target.tenant_id
               AND channel.platform = target.platform
              WHERE target.id = publication_analytics.target_id
                AND target.platform = 'vk'
                AND target.status = 'published'
                AND target.external_post_id = publication_analytics.external_post_id
                AND channel.status = 'connected'
          )
    """))


def downgrade():
    # The worker may already have completed a new measurement.
    pass
