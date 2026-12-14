"""Record physical carton shipments independently of sales."""

from alembic import op
import sqlalchemy as sa

revision = "r24fa0b98e6c"
down_revision = "q13e9fa87d5b"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "carton_shipments",
        sa.Column("shipment_id", sa.Text(), primary_key=True),
        sa.Column("carton_id", sa.Text(), sa.ForeignKey("packing_cartons.carton_id"), nullable=False, unique=True),
        sa.Column("owner", sa.Text(), nullable=False),
        sa.Column("carton_name", sa.Text(), nullable=False),
        sa.Column("contents", sa.Text(), nullable=False),
        sa.Column("confirmed_carton", sa.Text(), nullable=False),
        sa.Column("shipped_at", sa.Text(), nullable=False),
        if_not_exists=op.get_context().dialect.name == "sqlite",
    )


def downgrade():
    if op.get_bind().execute(sa.text("SELECT shipment_id FROM carton_shipments LIMIT 1")).first():
        raise RuntimeError("Preserve recorded carton shipments before downgrading.")
    op.drop_table("carton_shipments")
