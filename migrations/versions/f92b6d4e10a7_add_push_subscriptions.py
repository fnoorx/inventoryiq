"""Store owner-bound device notification consent without activating push."""

from alembic import op
import sqlalchemy as sa

revision = "f92b6d4e10a7"
down_revision = "e61a8c2d90b3"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "push_subscriptions",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("endpoint", sa.Text(), nullable=False, unique=True),
        sa.Column("owner", sa.Text(), nullable=False),
        sa.Column("p256dh", sa.Text(), nullable=False),
        sa.Column("auth", sa.Text(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
    )
    op.create_index("push_subscriptions_owner_idx", "push_subscriptions", ["owner"])


def downgrade():
    op.drop_index("push_subscriptions_owner_idx", table_name="push_subscriptions")
    op.drop_table("push_subscriptions")
