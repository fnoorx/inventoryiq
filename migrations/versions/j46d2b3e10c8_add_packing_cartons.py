"""Add app-owned carton and physical-unit assignments.

Revision ID: j46d2b3e10c8
Revises: i35c9a1e74d2
"""

from alembic import op
import sqlalchemy as sa


revision = "j46d2b3e10c8"
down_revision = "i35c9a1e74d2"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "packing_cartons",
        sa.Column("carton_id", sa.Text(), primary_key=True),
        sa.Column("create_request_id", sa.Text(), nullable=False, unique=True),
        sa.Column("owner", sa.Text(), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    op.create_table(
        "packing_items",
        sa.Column("assignment_id", sa.Text(), primary_key=True),
        sa.Column("carton_id", sa.Text(), sa.ForeignKey("packing_cartons.carton_id"), nullable=False),
        sa.Column("inventory_id", sa.Text(), sa.ForeignKey("inventory_units.inventory_id"), nullable=False),
        sa.Column("pack_request_id", sa.Text(), nullable=False, unique=True),
        sa.Column("owner", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("packed_at", sa.Text(), nullable=False),
        sa.Column("unpacked_at", sa.Text()),
    )
    op.create_index("packing_items_carton_idx", "packing_items", ["carton_id"])
    op.create_index(
        "packing_items_one_active_unit_idx", "packing_items", ["inventory_id"],
        unique=True, sqlite_where=sa.text("state = 'packed'"),
        postgresql_where=sa.text("state = 'packed'"),
    )


def downgrade():
    op.drop_index("packing_items_one_active_unit_idx", table_name="packing_items")
    op.drop_index("packing_items_carton_idx", table_name="packing_items")
    op.drop_table("packing_items")
    op.drop_table("packing_cartons")
