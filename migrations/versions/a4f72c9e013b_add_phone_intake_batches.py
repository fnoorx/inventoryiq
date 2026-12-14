"""Preserve reviewed phone purchase batches and before/after inventory snapshots."""
from alembic import op
import sqlalchemy as sa

revision = "a4f72c9e013b"
down_revision = "e3a7b9c1d2f4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "phone_intake_batches",
        sa.Column("request_id", sa.Text(), primary_key=True),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("inventory_ids_json", sa.Text(), nullable=False),
        sa.Column("before_snapshot_json", sa.Text(), nullable=False),
        sa.Column("after_snapshot_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
    )


def downgrade():
    op.drop_table("phone_intake_batches")
