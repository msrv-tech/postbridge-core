"""Preserve an enrolled tenant's first confirmed or unresolved delivery across deletion."""

import sqlalchemy as sa
from alembic import op

from postbridge.models.domain import FirstDeliveryObservationOrm

revision = "20261224_first_delivery"
down_revision = "20261223_material_source_pause"
branch_labels = None
depends_on = None

_CONFIRMATION = """
CREATE FUNCTION first_delivery_is_confirmed(
    target_status varchar, published_at timestamptz, external_post_id varchar
) RETURNS boolean LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT target_status = 'published'
           AND published_at IS NOT NULL
           AND coalesce(external_post_id ~ '[^[:space:]]', false)
$$
"""

_ARCHIVE_DELETE = """
CREATE FUNCTION archive_first_delivery_on_target_delete() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    -- Delivery writes stay on publication_targets. Only a removal folds its evidence into the
    -- tenant witness. The same row is also removed when the whole tenant is being deleted.
    IF first_delivery_is_confirmed(OLD.status, OLD.published_at, OLD.external_post_id) THEN
        UPDATE first_delivery_observations
           SET deleted_confirmed_at = least(deleted_confirmed_at, OLD.published_at)
         WHERE tenant_id = OLD.tenant_id AND expires_at > statement_timestamp();
    ELSE
        UPDATE first_delivery_observations
           SET deleted_unresolved_since = least(deleted_unresolved_since, OLD.created_at)
         WHERE tenant_id = OLD.tenant_id AND expires_at > statement_timestamp();
    END IF;
    RETURN OLD;
END
$$
"""

_TRIGGER = """
CREATE TRIGGER archive_first_delivery_on_target_delete
BEFORE DELETE ON publication_targets
FOR EACH ROW WHEN (
    NOT OLD.is_batch_import
    AND OLD.platform <> 'postbridge'
    AND OLD.status IN ('published', 'publishing', 'processing', 'unknown')
)
EXECUTE FUNCTION archive_first_delivery_on_target_delete()
"""


def upgrade():
    bind = op.get_bind()
    schema = sa.inspect(bind)
    column = next(
        (column for column in schema.get_columns("publication_targets") if column["name"] == "is_batch_import"),
        None,
    )
    if column is None:
        op.add_column(
            "publication_targets",
            sa.Column("is_batch_import", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    elif column["nullable"] or not isinstance(column["type"], sa.Boolean) or column["default"] != "false":
        raise RuntimeError("Incompatible publication_targets.is_batch_import")

    table = FirstDeliveryObservationOrm.__table__
    if not schema.has_table(table.name):
        table.create(bind)
    else:
        # The public baseline creates tables from current metadata.
        columns = {
            c["name"]: (c["type"].compile(dialect=bind.dialect), c["nullable"])
            for c in schema.get_columns(table.name)
        }
        expected = {c.name: (c.type.compile(dialect=bind.dialect), c.nullable) for c in table.columns}
        foreign_keys = schema.get_foreign_keys(table.name)
        if (columns != expected or schema.get_pk_constraint(table.name)["constrained_columns"] != ["tenant_id"]
                or len(foreign_keys) != 1
                or foreign_keys[0]["constrained_columns"] != ["tenant_id"]
                or foreign_keys[0]["referred_table"] != "tenants"
                or foreign_keys[0]["referred_columns"] != ["id"]
                or foreign_keys[0].get("options", {}).get("ondelete") != "CASCADE"):
            raise RuntimeError("Incompatible first_delivery_observations table")

    op.execute(_CONFIRMATION)
    op.execute(_ARCHIVE_DELETE)
    op.execute(_TRIGGER)


def downgrade():
    op.execute("DROP TRIGGER archive_first_delivery_on_target_delete ON publication_targets")
    op.execute("DROP FUNCTION archive_first_delivery_on_target_delete()")
    op.execute("DROP FUNCTION first_delivery_is_confirmed(varchar, timestamptz, varchar)")
    op.drop_table("first_delivery_observations")
    op.drop_column("publication_targets", "is_batch_import")
