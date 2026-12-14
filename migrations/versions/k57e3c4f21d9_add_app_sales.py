"""Add exact app sale records without changing existing inventory values.

Revision ID: k57e3c4f21d9
Revises: j46d2b3e10c8
"""

from alembic import op
import sqlalchemy as sa


revision = "k57e3c4f21d9"
down_revision = "j46d2b3e10c8"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "app_sales",
        sa.Column("sale_id", sa.Text(), primary_key=True),
        sa.Column("request_id", sa.Text(), nullable=False, unique=True),
        sa.Column("owner", sa.Text(), nullable=False),
        sa.Column("channel", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("sold_at", sa.Text(), nullable=False),
        sa.Column("item_price", sa.Text(), nullable=False),
        sa.Column("net_received", sa.Text()),
        sa.Column("platform_fee", sa.Text()),
        sa.Column("processing_fee", sa.Text()),
        sa.Column("shipping_charged", sa.Text()),
        sa.Column("postage_paid", sa.Text()),
        sa.Column("sales_tax", sa.Text()),
        sa.Column("profit", sa.Text()),
        sa.Column("mirror_state", sa.Text(), nullable=False),
        sa.Column("review_fingerprint", sa.Text(), nullable=False),
        sa.Column("old_values_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    op.create_table(
        "app_sale_items",
        sa.Column("sale_id", sa.Text(), sa.ForeignKey("app_sales.sale_id"), primary_key=True),
        sa.Column("inventory_id", sa.Text(), sa.ForeignKey("inventory_units.inventory_id"),
                  nullable=False, unique=True),
    )


def downgrade():
    op.drop_table("app_sale_items")
    op.drop_table("app_sales")
