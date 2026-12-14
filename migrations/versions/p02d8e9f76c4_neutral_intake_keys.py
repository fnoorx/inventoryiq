"""Rename historical intake keys without changing their values or constraints.

Revision ID: p02d8e9f76c4
Revises: o91c7a8d65b3
"""
from alembic import op

revision = "p02d8e9f76c4"
down_revision = "o91c7a8d65b3"
branch_labels = None
depends_on = None


def rename_postgres_constraints(*, reverse=False):
    """Rename only the standard unique constraints; custom names remain intact."""
    if op.get_bind().dialect.name != "postgresql":
        return
    for table in ("inventory_units", "label_scans"):
        old = f"{table}_discord_message_id_key"
        new = f"{table}_source_message_id_key"
        if reverse:
            old, new = new, old
        op.execute(f"""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM pg_constraint
                    WHERE conrelid = to_regclass('{table}')
                      AND conname = '{old}' AND contype = 'u'
                ) THEN
                    ALTER TABLE {table} RENAME CONSTRAINT {old} TO {new};
                END IF;
            END $$
        """)


def upgrade():
    op.alter_column("inventory_units", "discord_message_id", new_column_name="source_message_id")
    op.alter_column("label_scans", "discord_message_id", new_column_name="source_message_id")
    op.alter_column("label_scans", "discord_attachment_id", new_column_name="source_attachment_id")
    rename_postgres_constraints()


def downgrade():
    rename_postgres_constraints(reverse=True)
    op.alter_column("label_scans", "source_attachment_id", new_column_name="discord_attachment_id")
    op.alter_column("label_scans", "source_message_id", new_column_name="discord_message_id")
    op.alter_column("inventory_units", "source_message_id", new_column_name="discord_message_id")
