"""Add isolated shipment records linked by permanent IDs.

Revision ID: l68f4d5a32e0
Revises: k57e3c4f21d9
"""
from alembic import op
import sqlalchemy as sa

revision = "l68f4d5a32e0"
down_revision = "k57e3c4f21d9"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("app_shipments",
        sa.Column("shipment_id", sa.Text(), primary_key=True),
        sa.Column("request_id", sa.Text(), nullable=False, unique=True),
        sa.Column("owner", sa.Text(), nullable=False),
        sa.Column("sale_id", sa.Text(), sa.ForeignKey("app_sales.sale_id"), nullable=False),
        sa.Column("carton_id", sa.Text(), sa.ForeignKey("packing_cartons.carton_id"), nullable=False),
        sa.Column("inventory_id", sa.Text(), sa.ForeignKey("inventory_units.inventory_id"), nullable=False),
        sa.Column("state", sa.Text(), nullable=False), sa.Column("carrier", sa.Text()),
        sa.Column("service", sa.Text()), sa.Column("tracking", sa.Text()),
        sa.Column("review_fingerprint", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False))
    op.create_index("app_shipments_one_active_unit_idx", "app_shipments", ["inventory_id"],
                    unique=True, sqlite_where=sa.text("state != 'failed'"),
                    postgresql_where=sa.text("state != 'failed'"))


def downgrade():
    op.drop_index("app_shipments_one_active_unit_idx", table_name="app_shipments")
    op.drop_table("app_shipments")
