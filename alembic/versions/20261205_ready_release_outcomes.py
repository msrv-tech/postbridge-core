"""Record terminal outcomes even for slots without a publication target."""
from alembic import op
from sqlalchemy import UniqueConstraint, inspect

from postbridge.models.ready_release import ReadyReleaseOutcomeOrm

revision = "20261205_ready_release_outcomes"
down_revision = "20261205_ready_release_buffer"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    table = ReadyReleaseOutcomeOrm.__table__
    inspector = inspect(connection)
    if not inspector.has_table(table.name):
        table.create(connection)
        return
    # Fresh installations may already have this table from the public metadata baseline.
    columns = {column["name"]: column["nullable"] for column in inspector.get_columns(table.name)}
    unique = {tuple(key["column_names"]) for key in inspector.get_unique_constraints(table.name)}
    indexes = {tuple(key["column_names"]) for key in inspector.get_indexes(table.name)}
    primary_key = inspector.get_pk_constraint(table.name)["constrained_columns"]
    if (columns != {column.name: column.nullable for column in table.columns}
            or not {tuple(key.columns.keys()) for key in table.constraints if isinstance(key, UniqueConstraint)} <= unique
            or not {tuple(index.columns.keys()) for index in table.indexes} <= indexes
            or primary_key != list(table.primary_key.columns.keys())):
        raise RuntimeError(f"Incompatible existing table {table.name}")


def downgrade():
    ReadyReleaseOutcomeOrm.__table__.drop(op.get_bind())
