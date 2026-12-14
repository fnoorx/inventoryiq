"""Store InventoryIQ job outcomes for both installed devices."""

from alembic import op
import sqlalchemy as sa

revision = "d87c4b2a6e09"
down_revision = "c84e2b19d05a"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "activity_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("event_key", sa.Text(), nullable=False, unique=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("severity", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("detail", sa.Text()),
        sa.Column("action_url", sa.Text()),
        sa.Column("occurred_at", sa.Text(), nullable=False),
        sa.Column("read_at", sa.Text()),
    )


def downgrade():
    op.drop_table("activity_events")
