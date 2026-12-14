"""Durable owner-bound actionable activity delivery; no automatic dispatch."""

from alembic import op
import sqlalchemy as sa

revision = "g13a7c9e42b8"
down_revision = "f92b6d4e10a7"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "push_deliveries",
        sa.Column("event_id", sa.Integer(), sa.ForeignKey("activity_events.id"), primary_key=True),
        sa.Column("subscription_id", sa.Text(), sa.ForeignKey("push_subscriptions.id"), primary_key=True),
        sa.Column("owner", sa.Text(), nullable=False),
        sa.Column("subscription_version", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("available_at", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.Column("status_code", sa.Integer()),
    )
    op.create_index("push_deliveries_due_idx", "push_deliveries", ["owner", "state", "available_at"])


def downgrade():
    op.drop_index("push_deliveries_due_idx", table_name="push_deliveries")
    op.drop_table("push_deliveries")
