"""add reconcile audit and repricer fields

Revision ID: 7c41e9a2b5d3
Revises: d760594bf6a4
Create Date: 2026-10-09 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '7c41e9a2b5d3'
down_revision: Union[str, Sequence[str], None] = 'd760594bf6a4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# services/database_schema.py migrate_to_version_3 mirrors this for local SQLite.


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('inventory_units', sa.Column('floor_override', sa.Numeric(12, 2), nullable=True))
    op.add_column(
        'inventory_units',
        sa.Column('repricer_blocked', sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column('inventory_units', sa.Column('repricer_block_reason', sa.Text(), nullable=True))
    op.create_table('inventory_audit',
    sa.Column('audit_id', sa.Text(), nullable=False),
    sa.Column('inventory_id', sa.Text(), nullable=False),
    sa.Column('field', sa.Text(), nullable=False),
    sa.Column('old_value', sa.Text(), nullable=True),
    sa.Column('new_value', sa.Text(), nullable=True),
    sa.Column('source', sa.Text(), nullable=False),
    sa.Column('changed_at', sa.Text(), nullable=False),
    sa.ForeignKeyConstraint(['inventory_id'], ['inventory_units.inventory_id']),
    sa.PrimaryKeyConstraint('audit_id')
    )
    op.create_index('inventory_audit_inventory_id_idx', 'inventory_audit', ['inventory_id'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('inventory_audit_inventory_id_idx', table_name='inventory_audit')
    op.drop_table('inventory_audit')
    op.drop_column('inventory_units', 'repricer_block_reason')
    op.drop_column('inventory_units', 'repricer_blocked')
    op.drop_column('inventory_units', 'floor_override')
