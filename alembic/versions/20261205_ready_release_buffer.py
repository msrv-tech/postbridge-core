"""Add optional ready-release buffers without changing existing schedules."""

from alembic import op
from sqlalchemy import UniqueConstraint, inspect

from postbridge.models.ready_release import ReadyReleaseBufferOrm, ReadyReleaseOrm

revision = "20261205_ready_release_buffer"
down_revision = "20261201_vk_analytics_retry"
branch_labels = None
depends_on = None

TABLES = (ReadyReleaseBufferOrm.__table__, ReadyReleaseOrm.__table__)


def upgrade():
    connection = op.get_bind()
    for table in TABLES:
        inspector = inspect(connection)
        if inspector.has_table(table.name):
            # The public baseline can already have created tables from current metadata.
            existing = {column["name"]: column["nullable"] for column in inspector.get_columns(table.name)}
            expected = {column.name: column.nullable for column in table.columns}
            actual_unique = {tuple(key["column_names"]) for key in inspector.get_unique_constraints(table.name)}
            unique = {tuple(key.columns.keys()) for key in table.constraints if isinstance(key, UniqueConstraint)}
            primary_key = inspector.get_pk_constraint(table.name)["constrained_columns"]
            if existing != expected or not unique <= actual_unique or primary_key != list(table.primary_key.columns.keys()):
                raise RuntimeError(f"Incompatible existing table {table.name}")
        else:
            table.create(connection)


def downgrade():
    for table in reversed(TABLES):
        table.drop(op.get_bind())
