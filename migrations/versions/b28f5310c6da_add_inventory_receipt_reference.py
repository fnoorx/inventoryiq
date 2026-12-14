"""Store purchase/receipt reference on each permanent physical unit."""
from alembic import op
import sqlalchemy as sa

revision = "b28f5310c6da"
down_revision = "a4f72c9e013b"
branch_labels = None
depends_on = None


def upgrade():
    from alembic import context
    if not context.is_offline_mode():
        from services.purchase_reference_migration import saved_phone_references
        connection = op.get_bind()
        batches = connection.execute(sa.text("SELECT payload_json, inventory_ids_json FROM phone_intake_batches")).all()
        units = connection.execute(sa.text("SELECT inventory_id FROM inventory_units")).all()
        references = saved_phone_references(batches, ((row[0], "") for row in units))
    op.add_column("inventory_units", sa.Column("receipt_reference", sa.Text(), nullable=False, server_default=""))
    if not context.is_offline_mode():
        for inventory_id, reference in references:
            connection.execute(sa.text("UPDATE inventory_units SET receipt_reference = :reference WHERE inventory_id = :inventory_id AND receipt_reference = ''"), {"reference": reference, "inventory_id": inventory_id})


def downgrade():
    op.drop_column("inventory_units", "receipt_reference")
