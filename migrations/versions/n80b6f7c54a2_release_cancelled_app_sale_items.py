"""Let a cancelled app sale release its unit so it can be sold again.

Adds app_sale_items.released_at, replaces the plain unique inventory_id with a
partial unique index over unreleased items, and backfills cancelled sales with
their own created_at.

Revision ID: n80b6f7c54a2
Revises: m79a5e6b43f1
"""
from alembic import context, op
import sqlalchemy as sa

revision = "n80b6f7c54a2"
down_revision = "m79a5e6b43f1"
branch_labels = None
depends_on = None

INDEX = "app_sale_items_active_unit_idx"
# k57e3c4f21d9 used an unnamed unique=True; this is PostgreSQL's default name.
DEFAULT_UNIQUE_NAME = "app_sale_items_inventory_id_key"


def _sqlite_rebuild(columns_sql, select_sql):
    bind = op.get_bind()
    before = bind.exec_driver_sql(
        "SELECT sale_id, inventory_id FROM app_sale_items ORDER BY sale_id").fetchall()
    op.execute(f"CREATE TABLE app_sale_items_rebuild ({columns_sql})")
    op.execute(f"INSERT INTO app_sale_items_rebuild {select_sql}")
    after = bind.exec_driver_sql(
        "SELECT sale_id, inventory_id FROM app_sale_items_rebuild ORDER BY sale_id").fetchall()
    if [tuple(row) for row in after] != [tuple(row) for row in before]:
        raise RuntimeError("app_sale_items rebuild did not copy every row exactly.")
    op.execute("DROP TABLE app_sale_items")
    op.execute("ALTER TABLE app_sale_items_rebuild RENAME TO app_sale_items")


def _inventory_unique_names(bind):
    if context.is_offline_mode():
        return [DEFAULT_UNIQUE_NAME]
    return [constraint["name"] for constraint in
            sa.inspect(bind).get_unique_constraints("app_sale_items")
            if constraint["column_names"] == ["inventory_id"]]


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        _sqlite_rebuild(
            "sale_id TEXT NOT NULL PRIMARY KEY REFERENCES app_sales(sale_id), "
            "inventory_id TEXT NOT NULL REFERENCES inventory_units(inventory_id), "
            "released_at TEXT",
            "(sale_id, inventory_id, released_at) "
            "SELECT items.sale_id, items.inventory_id, "
            "CASE WHEN sales.state = 'cancelled' THEN sales.created_at END "
            "FROM app_sale_items AS items "
            "LEFT JOIN app_sales AS sales ON sales.sale_id = items.sale_id")
    else:
        names = _inventory_unique_names(bind)
        if len(names) != 1:
            raise RuntimeError(f"Expected one unique constraint on app_sale_items.inventory_id, found {names}.")
        op.add_column("app_sale_items", sa.Column("released_at", sa.Text()))
        op.drop_constraint(names[0], "app_sale_items", type_="unique")
        op.execute("""
            UPDATE app_sale_items SET released_at = (
                SELECT sales.created_at FROM app_sales AS sales
                WHERE sales.sale_id = app_sale_items.sale_id)
            WHERE sale_id IN (SELECT sale_id FROM app_sales WHERE state = 'cancelled')""")
    op.create_index(INDEX, "app_sale_items", ["inventory_id"], unique=True,
                    sqlite_where=sa.text("released_at IS NULL"),
                    postgresql_where=sa.text("released_at IS NULL"))


def downgrade():
    bind = op.get_bind()
    if not context.is_offline_mode():
        duplicated = bind.exec_driver_sql(
            "SELECT inventory_id FROM app_sale_items GROUP BY inventory_id "
            "HAVING COUNT(*) > 1 ORDER BY inventory_id").fetchall()
        if duplicated:
            raise RuntimeError(
                "Cannot restore one sale item per unit: these units were sold again "
                "after a cancelled sale: " + ", ".join(row[0] for row in duplicated))
    op.drop_index(INDEX, table_name="app_sale_items")
    if bind.dialect.name == "sqlite":
        _sqlite_rebuild(
            "sale_id TEXT NOT NULL PRIMARY KEY REFERENCES app_sales(sale_id), "
            "inventory_id TEXT NOT NULL UNIQUE REFERENCES inventory_units(inventory_id)",
            "(sale_id, inventory_id) SELECT sale_id, inventory_id FROM app_sale_items")
    else:
        op.drop_column("app_sale_items", "released_at")
        op.create_unique_constraint(DEFAULT_UNIQUE_NAME, "app_sale_items", ["inventory_id"])
