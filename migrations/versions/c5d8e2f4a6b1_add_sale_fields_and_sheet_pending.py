"""add sale fields and sheet pending fields

Revision ID: c5d8e2f4a6b1
Revises: 9e2b4c6d8a10
Create Date: 2026-10-12 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c5d8e2f4a6b1'
down_revision: Union[str, Sequence[str], None] = '9e2b4c6d8a10'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# services/database_schema.py migrate_to_version_5 mirrors this for local SQLite.


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('inventory_units', sa.Column('sale_date', sa.Text(), nullable=True))
    op.add_column('inventory_units', sa.Column('payout', sa.Numeric(12, 2), nullable=True))
    op.add_column('inventory_units', sa.Column('platform', sa.Text(), nullable=True))
    op.add_column('inventory_units', sa.Column('sheet_pending_fields', sa.Text(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('inventory_units', 'sheet_pending_fields')
    op.drop_column('inventory_units', 'platform')
    op.drop_column('inventory_units', 'payout')
    op.drop_column('inventory_units', 'sale_date')
