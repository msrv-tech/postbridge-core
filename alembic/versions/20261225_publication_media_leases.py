"""Store durable media preparation reservations and provider fetch leases."""

import sqlalchemy as sa
from alembic import op

from postbridge.models.domain import PublicationMediaDerivativeOrm, PublicationMediaLeaseOrm

revision = "20261225_publication_media"
down_revision = "20261224_first_delivery"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    schema = sa.inspect(bind)
    for model in (PublicationMediaDerivativeOrm, PublicationMediaLeaseOrm):
        table = model.__table__
        if not schema.has_table(table.name):
            table.create(bind)
            continue
        # The public baseline may already have created the current tables.
        columns = {
            c["name"]: (c["type"].compile(dialect=bind.dialect), c["nullable"])
            for c in schema.get_columns(table.name)
        }
        expected = {c.name: (c.type.compile(dialect=bind.dialect), c.nullable) for c in table.columns}
        primary_key = schema.get_pk_constraint(table.name)["constrained_columns"]
        indexes = {
            i["name"]: (i["column_names"], i["unique"]) for i in schema.get_indexes(table.name)
        }
        expected_indexes = {
            i.name: ([column.name for column in i.columns], i.unique) for i in table.indexes
        }
        if columns != expected or primary_key != list(table.primary_key.columns.keys()) or indexes != expected_indexes:
            raise RuntimeError(f"Incompatible publication media lifecycle table {table.name}")
        foreign_keys = schema.get_foreign_keys(table.name)
        if model is PublicationMediaLeaseOrm:
            if len(foreign_keys) != 1 or (
                foreign_keys[0]["constrained_columns"], foreign_keys[0]["referred_table"],
                foreign_keys[0]["referred_columns"], foreign_keys[0]["options"].get("ondelete")
            ) != (["derivative_id"], "publication_media_derivatives", ["id"], "CASCADE"):
                raise RuntimeError("Incompatible publication media lease foreign key")
        elif foreign_keys:
            raise RuntimeError("Publication media derivatives must survive parent deletion")
    predicate = next(i for i in schema.get_indexes("publication_media_derivatives")
                     if i["name"] == "ux_pub_media_live_identity")["dialect_options"].get("postgresql_where", "")
    if "state" not in predicate or "<>" not in predicate or "deleting" not in predicate:
        raise RuntimeError("Publication media live identity index must exclude tombstones")


def downgrade():
    op.drop_table("publication_media_leases")
    op.drop_table("publication_media_derivatives")
