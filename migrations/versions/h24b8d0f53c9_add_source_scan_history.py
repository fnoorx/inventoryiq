"""Durable sanitized source research history; no provider or business writes."""

from alembic import op
import sqlalchemy as sa

revision = "h24b8d0f53c9"
down_revision = "g13a7c9e42b8"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "source_scan_history",
        sa.Column("sequence", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("id", sa.Text(), nullable=False, unique=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("category", sa.Text()),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("started_at", sa.Text(), nullable=False),
        sa.Column("finished_at", sa.Text()),
        sa.Column("result_json", sa.Text()),
    )
    op.create_index("source_scan_history_source_idx", "source_scan_history", ["source", "sequence"])


def downgrade():
    op.drop_index("source_scan_history_source_idx", table_name="source_scan_history")
    op.drop_table("source_scan_history")
