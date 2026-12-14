"""add repricer phase 2 schema

Revision ID: 9e2b4c6d8a10
Revises: 7c41e9a2b5d3
Create Date: 2026-10-10 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '9e2b4c6d8a10'
down_revision: Union[str, Sequence[str], None] = '7c41e9a2b5d3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# services/database_schema.py migrate_to_version_4 mirrors this for local SQLite.


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('inventory_units', sa.Column('order_number', sa.Text(), nullable=True))
    op.add_column('inventory_units', sa.Column('stockx_listing_id', sa.Text(), nullable=True))
    op.create_index('inventory_units_order_number_idx', 'inventory_units', ['order_number'], unique=True)
    op.create_index('inventory_units_stockx_listing_id_idx', 'inventory_units', ['stockx_listing_id'], unique=True)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('inventory_units_stockx_listing_id_idx', table_name='inventory_units')
    op.drop_index('inventory_units_order_number_idx', table_name='inventory_units')
    op.drop_column('inventory_units', 'stockx_listing_id')
    op.drop_column('inventory_units', 'order_number')
