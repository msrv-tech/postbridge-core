"""Persist immutable scoped receipts for explicitly selected publication targets."""

from alembic import op
from sqlalchemy import inspect

from postbridge.models.domain import ReviewedPublicationOrm

revision = "20261217_reviewed_publications"
down_revision = "20261208_material_mcp_refill"
branch_labels = None
depends_on = None


def upgrade():
    table = ReviewedPublicationOrm.__table__
    bind = op.get_bind()
    schema = inspect(bind)
    if not schema.has_table(table.name):
        table.create(bind)
        return
    # Fresh installations may already have the table through the metadata baseline.
    columns = {column["name"]: column for column in schema.get_columns(table.name)}
    constraints = {
        row["name"]: row["column_names"] for row in schema.get_unique_constraints(table.name)
    }
    primary_key = schema.get_pk_constraint(table.name)["constrained_columns"]
    references = {
        (tuple(row["constrained_columns"]), row["referred_table"], tuple(row["referred_columns"]))
        for row in schema.get_foreign_keys(table.name)
        if row.get("options", {}).get("ondelete") == "CASCADE"
    }
    if (set(columns) != set(table.columns.keys()) or any(
        column.nullable != columns[column.name]["nullable"]
        or column.type.compile(dialect=bind.dialect) != columns[column.name]["type"].compile(dialect=bind.dialect)
        for column in table.columns
    ) or primary_key != ["publication_plan_id"]
        or constraints.get("uq_reviewed_publications_tenant_key") != ["tenant_id", "request_key"]
        or references != {
            (("publication_plan_id",), "publication_plans", ("id",)), (("tenant_id",), "tenants", ("id",)),
        }):
        raise RuntimeError("Incompatible reviewed_publications table")


def downgrade():
    op.drop_table("reviewed_publications")
