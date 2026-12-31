"""Store the durable receipt for one future video target reattachment."""

import sqlalchemy as sa
from alembic import op

from postbridge.models.domain import VideoTargetRecoveryOrm

revision = "20261229_video_target_recovery"
down_revision = "20261225_publication_media"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    schema = sa.inspect(bind)
    table = VideoTargetRecoveryOrm.__table__
    if not schema.has_table(table.name):
        table.create(bind)
        return
    # Fresh installations may already have the current metadata from the public baseline.
    def column_shape(column_type, nullable):
        return column_type.compile(dialect=bind.dialect), nullable

    current = {c["name"]: column_shape(c["type"], c["nullable"]) for c in schema.get_columns(table.name)}
    expected = {c.name: column_shape(c.type, c.nullable) for c in table.columns}
    foreign_keys = schema.get_foreign_keys(table.name)
    if (current != expected or schema.get_pk_constraint(table.name)["constrained_columns"] != ["approval_id"]
            or len(foreign_keys) != 1
            or (foreign_keys[0]["constrained_columns"], foreign_keys[0]["referred_table"],
                foreign_keys[0]["referred_columns"], foreign_keys[0]["options"].get("ondelete"))
                != (["approval_id"], "video_publication_approvals", ["id"], "CASCADE")):
        raise RuntimeError("Incompatible video_target_recoveries table")


def downgrade():
    table = VideoTargetRecoveryOrm.__table__
    if op.get_bind().scalar(sa.select(table.c.approval_id).limit(1)) is not None:
        raise RuntimeError("Retain existing video target recovery receipts during application rollback")
    op.drop_table(table.name)
