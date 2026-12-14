"""A cancelled app sale releases its unit on both local schema paths."""

from io import StringIO
from pathlib import Path
import sqlite3

from alembic import command
from alembic.config import Config
import pytest

from services import database_schema

ROOT = Path(__file__).resolve().parents[2]


def config():
    result = Config(output_buffer=StringIO())
    result.set_main_option("script_location", str(ROOT / "migrations"))
    return result


def seed(connection):
    """Two units: one cancelled sale (released) and one active sale."""
    for inventory_id in ("INV-000001", "INV-000002"):
        connection.execute(
            "INSERT INTO inventory_units (inventory_id, location, purchase_date, item_type, style_code, "
            "product_name, size, price_paid, total_cost, status, sheet_sync_status, created_at, updated_at) "
            "VALUES (?, 'S1', '11/01/2026', 'Footwear', 'T-1', 'Synthetic', '9', 1.0, 1.13, 'Inventory', "
            "'synced', 'c', 'u')", (inventory_id,))
    for sale_id, state, created in (("a" * 32, "cancelled", "2026-11-15T10:00:00Z"),
                                    ("b" * 32, "sold", "2026-11-15T11:00:00Z")):
        connection.execute(
            "INSERT INTO app_sales (sale_id, request_id, owner, channel, state, sold_at, item_price, "
            "mirror_state, review_fingerprint, old_values_json, created_at) "
            "VALUES (?, ?, 'owner', 'direct', ?, 's', '2.00', 'synced', 'f', '{}', ?)",
            (sale_id, sale_id[::-1] + "r", state, created))
    connection.execute("INSERT INTO app_sale_items (sale_id, inventory_id) VALUES (?, 'INV-000001')", ("a" * 32,))
    connection.execute("INSERT INTO app_sale_items (sale_id, inventory_id) VALUES (?, 'INV-000002')", ("b" * 32,))


def items(connection):
    return connection.execute(
        "SELECT sale_id, inventory_id, released_at FROM app_sale_items ORDER BY sale_id").fetchall()


EXPECTED = [("a" * 32, "INV-000001", "2026-11-15T10:00:00Z"), ("b" * 32, "INV-000002", None)]


def inventoryiq(connection, sale_id="c" * 32, inventory_id="INV-000001"):
    connection.execute(
        "INSERT INTO app_sales (sale_id, request_id, owner, channel, state, sold_at, item_price, "
        "mirror_state, review_fingerprint, old_values_json, created_at) "
        "VALUES (?, ?, 'owner', 'direct', 'sold', 's', '3.00', 'synced', 'f', '{}', 'n')",
        (sale_id, sale_id + "r"))
    connection.execute("INSERT INTO app_sale_items (sale_id, inventory_id) VALUES (?, ?)", (sale_id, inventory_id))


def test_sqlite_v19_to_v20_backfills_released_items_and_keeps_rows(tmp_path):
    path = tmp_path / "v19.sqlite3"
    database_schema.ensure_database_schema(path)
    with sqlite3.connect(path) as connection:
        # Recreate the exact v19 table shape in this disposable copy.
        connection.executescript("""
            DROP INDEX app_sale_items_active_unit_idx;
            DROP TABLE app_sale_items;
            CREATE TABLE app_sale_items (
                sale_id TEXT PRIMARY KEY REFERENCES app_sales(sale_id),
                inventory_id TEXT NOT NULL UNIQUE REFERENCES inventory_units(inventory_id));
        """)
        seed(connection)
        connection.execute("PRAGMA user_version = 19")
    database_schema._initialized_files.clear()
    database_schema.ensure_database_schema(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == database_schema.CURRENT_SCHEMA_VERSION
        assert items(connection) == EXPECTED
        inventoryiq(connection)
        with pytest.raises(sqlite3.IntegrityError):
            inventoryiq(connection, "d" * 32, "INV-000001")
    database_schema._initialized_files.clear()
    database_schema.ensure_database_schema(path)  # A repeat run changes nothing.
    with sqlite3.connect(path) as connection:
        assert items(connection)[:2] == EXPECTED and len(items(connection)) == 3


def test_alembic_m79_to_n80_backfills_refuses_two_active_and_downgrade_guard(monkeypatch, tmp_path):
    path = tmp_path / "alembic.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path.as_posix()}")
    command.upgrade(config(), "m79a5e6b43f1")
    with sqlite3.connect(path) as connection:
        seed(connection)
    command.upgrade(config(), "n80b6f7c54a2")
    with sqlite3.connect(path) as connection:
        assert items(connection) == EXPECTED
        inventoryiq(connection)
        with pytest.raises(sqlite3.IntegrityError):
            inventoryiq(connection, "d" * 32, "INV-000001")
    with pytest.raises(RuntimeError, match="INV-000001"):
        command.downgrade(config(), "m79a5e6b43f1")
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "n80b6f7c54a2"
        assert len(items(connection)) == 3
        connection.execute("DELETE FROM app_sale_items WHERE sale_id = ?", ("c" * 32,))
    command.downgrade(config(), "m79a5e6b43f1")
    with sqlite3.connect(path) as connection:
        assert "released_at" not in {row[1] for row in connection.execute("PRAGMA table_info(app_sale_items)")}
        assert connection.execute(
            "SELECT sale_id, inventory_id FROM app_sale_items ORDER BY sale_id").fetchall() == [
            row[:2] for row in EXPECTED]
        with pytest.raises(sqlite3.IntegrityError):
            inventoryiq(connection)


def test_alembic_n80_postgres_sql_drops_the_plain_unique_and_adds_partial_index(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://test:test@127.0.0.1/synthetic")
    cfg = config()
    command.upgrade(cfg, "m79a5e6b43f1:n80b6f7c54a2", sql=True)
    sql = cfg.output_buffer.getvalue()
    assert "ALTER TABLE app_sale_items ADD COLUMN released_at TEXT" in sql
    assert "DROP CONSTRAINT app_sale_items_inventory_id_key" in sql
    assert "CREATE UNIQUE INDEX app_sale_items_active_unit_idx ON app_sale_items (inventory_id) WHERE released_at IS NULL" in sql
