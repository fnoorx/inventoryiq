"""Give inventory_units an optional app request ID beside the Discord message ID.

Additive and backward compatible with the deployed Discord bot: discord_*
columns keep their names, values and uniqueness. inventory_units gains a
nullable unique app_request_id plus the fingerprint of the original request.
label_scans is unchanged: the app has no label-photo intake (owner decision
2026-11-16), so Discord label scans keep their NOT NULL Discord keys.

Revision ID: o91c7a8d65b3
Revises: n80b6f7c54a2
"""
from alembic import context, op
import sqlalchemy as sa

revision = "o91c7a8d65b3"
down_revision = "n80b6f7c54a2"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("inventory_units", sa.Column("app_request_id", sa.Text()))
    op.add_column("inventory_units", sa.Column("app_request_fingerprint", sa.Text()))
    op.create_index("inventory_units_app_request_id_idx", "inventory_units",
                    ["app_request_id"], unique=True)


def downgrade():
    if not context.is_offline_mode():
        app_units = op.get_bind().exec_driver_sql(
            "SELECT COUNT(*) FROM inventory_units WHERE app_request_id IS NOT NULL").scalar_one()
        if app_units:
            raise RuntimeError(
                f"Cannot drop app request IDs: {app_units} inventory units were created by the app.")
    op.drop_index("inventory_units_app_request_id_idx", table_name="inventory_units")
    op.drop_column("inventory_units", "app_request_fingerprint")
    op.drop_column("inventory_units", "app_request_id")
