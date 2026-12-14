"""Keep per-device routine alerts off until the owner opts in.

Revision ID: i35c9a1e74d2
Revises: h24b8d0f53c9
"""

from alembic import op
import sqlalchemy as sa


revision = "i35c9a1e74d2"
down_revision = "h24b8d0f53c9"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("push_subscriptions", sa.Column(
        "routine_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    op.drop_column("push_subscriptions", "routine_enabled")
