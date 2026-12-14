"""add repricer switch, runs and decisions

Revision ID: e3a7b9c1d2f4
Revises: c5d8e2f4a6b1
Create Date: 2026-10-14 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e3a7b9c1d2f4'
down_revision: Union[str, Sequence[str], None] = 'c5d8e2f4a6b1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# services/database_schema.py migrate_to_version_6 mirrors this for local SQLite.

MONEY = sa.Numeric(12, 2)


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('inventory_units', sa.Column('identity_hold', sa.Text(), nullable=True))
    op.create_table('repricer_state',
    sa.Column('name', sa.Text(), nullable=False),
    sa.Column('enabled', sa.Boolean(), nullable=False),
    sa.Column('changed_by', sa.Text(), nullable=True),
    sa.Column('changed_at', sa.Text(), nullable=False),
    sa.PrimaryKeyConstraint('name')
    )
    op.create_table('repricer_runs',
    sa.Column('run_id', sa.Text(), nullable=False),
    sa.Column('trigger', sa.Text(), nullable=False),
    sa.Column('utc_day', sa.Text(), nullable=False),
    sa.Column('started_at', sa.Text(), nullable=False),
    sa.Column('finished_at', sa.Text(), nullable=True),
    sa.Column('status', sa.Text(), nullable=False),
    sa.Column('requests_made', sa.Integer(), server_default='0', nullable=False),
    sa.Column('note', sa.Text(), nullable=True),
    sa.PrimaryKeyConstraint('run_id')
    )
    op.create_index('repricer_runs_utc_day_idx', 'repricer_runs', ['utc_day'], unique=False)
    op.create_table('repricer_decisions',
    sa.Column('decision_id', sa.Text(), nullable=False),
    sa.Column('run_id', sa.Text(), nullable=False),
    sa.Column('listing_id', sa.Text(), nullable=False),
    sa.Column('inventory_id', sa.Text(), nullable=True),
    sa.Column('inventory_type', sa.Text(), nullable=True),
    sa.Column('style_code', sa.Text(), nullable=True),
    sa.Column('size', sa.Text(), nullable=True),
    sa.Column('product_name', sa.Text(), nullable=True),
    sa.Column('current_ask', MONEY, nullable=True),
    sa.Column('beat_us', MONEY, nullable=True),
    sa.Column('lowest_ask', MONEY, nullable=True),
    sa.Column('highest_bid', MONEY, nullable=True),
    sa.Column('my_lowest_ask', MONEY, nullable=True),
    sa.Column('floor', MONEY, nullable=True),
    sa.Column('floor_kind', sa.Text(), nullable=True),
    sa.Column('total_cost', MONEY, nullable=True),
    sa.Column('min_ask', MONEY, nullable=True),
    sa.Column('target', MONEY, nullable=True),
    sa.Column('proposed', MONEY, nullable=True),
    sa.Column('payout_check', sa.Text(), nullable=True),
    sa.Column('stockx_payout', MONEY, nullable=True),
    sa.Column('formula_payout', MONEY, nullable=True),
    sa.Column('proposed_payout', MONEY, nullable=True),
    sa.Column('fee_settings', sa.Text(), nullable=True),
    sa.Column('action', sa.Text(), nullable=False),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.Column('detail', sa.Text(), nullable=True),
    sa.Column('flagged', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.ForeignKeyConstraint(['run_id'], ['repricer_runs.run_id']),
    sa.PrimaryKeyConstraint('decision_id')
    )
    op.create_index('repricer_decisions_run_id_idx', 'repricer_decisions', ['run_id'], unique=False)
    op.create_index('repricer_decisions_listing_id_idx', 'repricer_decisions', ['listing_id'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('repricer_decisions_listing_id_idx', table_name='repricer_decisions')
    op.drop_index('repricer_decisions_run_id_idx', table_name='repricer_decisions')
    op.drop_table('repricer_decisions')
    op.drop_index('repricer_runs_utc_day_idx', table_name='repricer_runs')
    op.drop_table('repricer_runs')
    op.drop_table('repricer_state')
    op.drop_column('inventory_units', 'identity_hold')
