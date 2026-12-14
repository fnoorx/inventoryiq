"""Claim InventoryIQ schedule slots before running them."""

from alembic import op
import sqlalchemy as sa

revision = "e61a8c2d90b3"
down_revision = "d87c4b2a6e09"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "app_job_runs",
        sa.Column("slot_id", sa.Text(), primary_key=True),
        sa.Column("job_name", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("claimed_at", sa.Text(), nullable=False),
        sa.Column("finished_at", sa.Text()),
        sa.Column("status", sa.Text()),
        sa.Column("summary", sa.Text()),
        sa.Column("detail", sa.Text()),
        sa.Column("error_type", sa.Text()),
    )


def downgrade():
    op.drop_table("app_job_runs")
