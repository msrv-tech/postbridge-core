"""Store the source-local archive search pause separately from user configuration."""

import sqlalchemy as sa
from alembic import op

revision = "20261223_material_source_pause"
down_revision = "20261217_reviewed_publications"
branch_labels = None
depends_on = None


def upgrade():
    columns = {column["name"]: column for column in sa.inspect(op.get_bind()).get_columns("agent_tasks")}
    existing = columns.get("material_source_backoff")
    if existing is None:
        op.add_column("agent_tasks", sa.Column("material_source_backoff", sa.JSON(), nullable=True))
    elif not existing["nullable"] or not isinstance(existing["type"], sa.JSON):
        raise RuntimeError("Incompatible agent_tasks.material_source_backoff")


def downgrade():
    op.drop_column("agent_tasks", "material_source_backoff")
