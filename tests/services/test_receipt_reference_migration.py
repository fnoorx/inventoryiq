import json
from pathlib import Path
import sqlite3

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from services import database_schema
from services.purchase_reference_migration import saved_phone_references


def config():
    result = Config()
    result.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "migrations"))
    return result


def batch(reference, ids):
    return json.dumps({"receipt_reference": reference}), json.dumps(ids)


@pytest.mark.parametrize("batches", [
    [batch("A", ["missing"])],
    [batch("A", ["unit", "unit"])],
    [batch("A", ["unit "])],
    [batch(" ", ["unit"])],
    [batch("A", ["unit"]), batch("B", ["unit"])],
    [("[]", "[]")],
    [("invalid", "[]")],
])
def test_ambiguous_or_invalid_metadata_is_rejected(batches):
    with pytest.raises(ValueError):
        saved_phone_references(batches, [("unit", "")])


def test_existing_reference_conflict_is_not_silently_overwritten():
    with pytest.raises(ValueError, match="Conflicting existing"):
        saved_phone_references([batch("0001", ["unit"])], [("unit", "0002")])
    assert dict(saved_phone_references([batch("0001", ["unit"])], [("unit", "0001")])) == {"unit": "0001"}


def test_online_sqlite_migration_preserves_all_old_rows_and_is_repeatable(monkeypatch, tmp_path):
    path = tmp_path / "receipt.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path.as_posix()}")
    command.upgrade(config(), "a4f72c9e013b")
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    with engine.begin() as connection:
        connection.execute(text("""INSERT INTO inventory_units
            (inventory_id, location, purchase_date, item_type, style_code, product_name, size,
             price_paid, total_cost, status, sheet_sync_status, created_at, updated_at)
            VALUES (:id, 'S1', '11/16/2026', 'Footwear', 'ZZ0003-903', 'Shoe', :size,
                    100.50, 113.57, 'Inventory', 'synced', 'now', 'now')"""),
            [{"id": "INV-000001", "size": "9W"}, {"id": "INV-000002", "size": "9.0"}])
        connection.execute(text("""INSERT INTO phone_intake_batches VALUES
            ('one', :payload, :ids, '{}', '{}', 'now')"""),
            dict(zip(("payload", "ids"), batch("0000123-R", ["INV-000001"]))))
    with engine.connect() as connection:
        before = [dict(row) for row in connection.execute(text("SELECT * FROM inventory_units ORDER BY inventory_id")).mappings()]
        batches_before = connection.execute(text("SELECT * FROM phone_intake_batches")).all()
    backup = tmp_path / "untouched-backup.db"
    with sqlite3.connect(path) as source, sqlite3.connect(backup) as destination:
        source.backup(destination)
    command.upgrade(config(), "b28f5310c6da")
    command.upgrade(config(), "b28f5310c6da")
    with engine.connect() as connection:
        after = [dict(row) for row in connection.execute(text("SELECT * FROM inventory_units ORDER BY inventory_id")).mappings()]
        assert [row.pop("receipt_reference") for row in after] == ["0000123-R", ""]
        assert after == before
        assert connection.execute(text("SELECT * FROM phone_intake_batches")).all() == batches_before
    with sqlite3.connect(backup) as original:
        assert "receipt_reference" not in {row[1] for row in original.execute("PRAGMA table_info(inventory_units)")}
        assert original.execute("SELECT COUNT(*) FROM inventory_units").fetchone()[0] == 2
    engine.dispose()


def test_sqlite_preflight_failure_occurs_before_ddl(monkeypatch, tmp_path):
    path = tmp_path / "bad.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path.as_posix()}")
    command.upgrade(config(), "a4f72c9e013b")
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO phone_intake_batches VALUES ('bad', :p, :i, '{}', '{}', 'now')"),
                           dict(zip(("p", "i"), batch("0001", ["MISSING"]))))
    with pytest.raises(ValueError, match="missing inventory ID"):
        command.upgrade(config(), "b28f5310c6da")
    assert "receipt_reference" not in {column["name"] for column in inspect(engine).get_columns("inventory_units")}
    with engine.connect() as connection:
        assert connection.execute(text("SELECT COUNT(*) FROM phone_intake_batches")).scalar_one() == 1
    engine.dispose()


def test_local_sqlite_path_rejects_conflict_before_column_addition():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("CREATE TABLE inventory_units (inventory_id TEXT PRIMARY KEY)")
    connection.execute("CREATE TABLE phone_intake_batches (payload_json TEXT, inventory_ids_json TEXT)")
    connection.execute("INSERT INTO inventory_units VALUES ('unit')")
    connection.executemany("INSERT INTO phone_intake_batches VALUES (?, ?)", [batch("A", ["unit"]), batch("B", ["unit"])])
    with pytest.raises(ValueError, match="Conflicting"):
        database_schema.migrate_to_version_8(connection)
    assert "receipt_reference" not in {row[1] for row in connection.execute("PRAGMA table_info(inventory_units)")}
    connection.close()
