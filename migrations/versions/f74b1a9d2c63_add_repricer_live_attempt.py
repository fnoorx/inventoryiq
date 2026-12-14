"""record guarded repricer price-change attempts

Revision ID: f74b1a9d2c63
Revises: e3a7b9c1d2f4
"""

from alembic import op
import sqlalchemy as sa


revision = "f74b1a9d2c63"
down_revision = "e3a7b9c1d2f4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("repricer_runs", sa.Column("mode", sa.Text(), server_default="shadow", nullable=False))
    for name in ("live_status", "live_operation_id", "live_checked_at", "live_note"):
        op.add_column("repricer_decisions", sa.Column(name, sa.Text(), nullable=True))


def downgrade() -> None:
    for name in ("live_note", "live_checked_at", "live_operation_id", "live_status"):
        op.drop_column("repricer_decisions", name)
    op.drop_column("repricer_runs", "mode")
