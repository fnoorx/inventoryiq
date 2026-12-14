"""Store optional per-device notification choices."""

from alembic import op
import sqlalchemy as sa

revision = "q13e9fa87d5b"
down_revision = "p02d8e9f76c4"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("push_subscriptions", sa.Column("category_preferences", sa.Text()))


def downgrade():
    op.drop_column("push_subscriptions", "category_preferences")
