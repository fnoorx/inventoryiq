"""Add persistent InventoryIQ repricer schedule mode and pause controls.

Revision ID: m79a5e6b43f1
Revises: l68f4d5a32e0
"""
from alembic import op
import sqlalchemy as sa

revision = "m79a5e6b43f1"
down_revision = "l68f4d5a32e0"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("repricer_app_controls",
        sa.Column("name", sa.Text(), primary_key=True),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("changed_by", sa.Text(), nullable=False),
        sa.Column("changed_at", sa.Text(), nullable=False))
    op.create_table("repricer_control_changes",
        sa.Column("request_id", sa.Text(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("old_value", sa.Text(), nullable=False),
        sa.Column("new_value", sa.Text(), nullable=False),
        sa.Column("old_version", sa.Integer(), nullable=False),
        sa.Column("new_version", sa.Integer(), nullable=False),
        sa.Column("changed_by", sa.Text(), nullable=False),
        sa.Column("changed_at", sa.Text(), nullable=False))


def downgrade():
    op.drop_table("repricer_control_changes")
    op.drop_table("repricer_app_controls")
