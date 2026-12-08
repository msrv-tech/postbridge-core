"""Store the durable material probe ticket for hosted ready refills."""
import sqlalchemy as sa
from alembic import op

revision = "20261208_material_mcp_refill"
down_revision = "20261205_ready_release_outcomes"
branch_labels = None
depends_on = None


def upgrade():
    columns = {column["name"]: column for column in sa.inspect(op.get_bind()).get_columns("ready_release_buffers")}
    existing = columns.get("material_refill")
    if existing is None:
        op.add_column("ready_release_buffers", sa.Column("material_refill", sa.JSON(), nullable=True))
    elif not existing["nullable"] or not isinstance(existing["type"], sa.JSON):
        raise RuntimeError("Incompatible ready_release_buffers.material_refill")


def downgrade():
    op.drop_column("ready_release_buffers", "material_refill")
