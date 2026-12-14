from io import StringIO
from pathlib import Path
import sqlite3

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from services import database_schema
from services.database_tables import metadata
from services.inventory_repository import InventoryRepository, InventoryUnitInput


ROOT_DIR = Path(__file__).resolve().parents[2]


def migration_config():
    config = Config(output_buffer=StringIO())
    config.set_main_option("script_location", str(ROOT_DIR / "migrations"))
    return config


@pytest.mark.parametrize("database_url", [None, "  "])
def test_alembic_requires_explicit_url(monkeypatch, tmp_path, database_url):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    if database_url is not None:
        monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("INVENTORY_DATABASE_PATH", str(tmp_path / "legacy.db"))
    (tmp_path / ".env").write_text("DATABASE_URL=sqlite:///implicit.db\n")

    with pytest.raises(RuntimeError, match="Set DATABASE_URL explicitly"):
        command.upgrade(migration_config(), "head", sql=True)

    assert not list(tmp_path.glob("*.db"))


def test_alembic_accepts_percent_encoded_url_without_connecting(monkeypatch):
    url = "postgresql+psycopg://test:pass%40word@127.0.0.1/test"
    monkeypatch.setenv("DATABASE_URL", url)
    config = migration_config()

    command.upgrade(config, "head", sql=True)

    assert config.get_main_option("sqlalchemy.url") == url


def test_verified_existing_sqlite_schema_can_be_stamped(monkeypatch, tmp_path):
    database_path = tmp_path / "existing.db"
    repository = InventoryRepository(database_path)
    item, _ = repository.create_unit(
        InventoryUnitInput(
            location="S1",
            purchase_date="2026-09-07",
            item_type="Footwear",
            style_code="TEST-001",
            product_name="Test Shoe",
            size="10",
            price_paid=100,
        ),
        source_message_id="adoption-check",
    )

    inspector = inspect(repository.engine)
    for table_name, table in metadata.tables.items():
        actual_columns = {
            column["name"] for column in inspector.get_columns(table_name)
        }
        assert actual_columns == set(table.c.keys())

    with repository.engine.connect() as connection:
        triggers = set(
            connection.execute(
                text("SELECT name FROM sqlite_master WHERE type = 'trigger'")
            ).scalars()
        )

    assert {
        "inventory_units_inventory_id_immutable",
        "inventory_sequence_no_delete",
        "label_scans_scan_id_immutable",
    }.issubset(triggers)

    monkeypatch.setenv(
        "DATABASE_URL",
        f"sqlite:///{database_path.resolve().as_posix()}",
    )
    command.stamp(migration_config(), "head")

    with repository.engine.connect() as connection:
        revision = connection.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one()

    assert revision == "r24fa0b98e6c"
    assert repository.get(item.inventory_id) == item


def sqlite_schema(engine) -> dict:
    """Tables, columns, indexes and foreign keys, comparable across schema paths."""

    # Known equivalences between the two paths in SQLite: FLOAT and REAL share
    # one storage type, and the local DDL omits NOT NULL on primary keys.
    inspector = inspect(engine)
    schema = {}
    for table_name in sorted(set(inspector.get_table_names()) - {"alembic_version"}):
        schema[table_name] = {
            "columns": {
                column["name"]: (
                    {"FLOAT": "REAL"}.get(
                        str(column["type"]).split("(")[0],
                        str(column["type"]).split("(")[0],
                    ),
                    column["nullable"] and not column["primary_key"],
                    str(column["default"]).strip("'") if column["default"] else None,
                )
                for column in inspector.get_columns(table_name)
            },
            "indexes": {
                index["name"]: (tuple(index["column_names"]), bool(index["unique"]))
                for index in inspector.get_indexes(table_name)
            },
            "foreign_keys": sorted(
                (tuple(key["constrained_columns"]), key["referred_table"])
                for key in inspector.get_foreign_keys(table_name)
            ),
        }
    return schema


def test_alembic_head_matches_the_local_sqlite_schema(monkeypatch, tmp_path):
    """Going back to local SQLite relies on both schema paths staying identical."""

    alembic_path = tmp_path / "alembic.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{alembic_path.as_posix()}")
    command.upgrade(migration_config(), "head")
    local = InventoryRepository(tmp_path / "local.db")

    alembic_engine = create_engine(f"sqlite:///{alembic_path.as_posix()}")
    try:
        alembic_schema = sqlite_schema(alembic_engine)
    finally:
        alembic_engine.dispose()
    local_schema = sqlite_schema(local.engine)

    assert alembic_schema == local_schema
    assert set(local_schema) == set(metadata.tables)
    columns = local_schema["inventory_units"]["columns"]
    assert columns["floor_override"][0] == "NUMERIC"
    assert columns["repricer_blocked"][1:] == (False, "0")


@pytest.mark.parametrize("branch_revision", ["f74b1a9d2c63", "b28f5310c6da"])
def test_both_existing_alembic_branches_reach_the_combined_head(monkeypatch, tmp_path, branch_revision):
    database_path = tmp_path / "branch.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{database_path.as_posix()}")
    config = migration_config()

    command.upgrade(config, branch_revision)
    command.upgrade(config, "head")

    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        inspector = inspect(engine)
        assert set(inspector.get_table_names()) - {"alembic_version"} == set(metadata.tables)
        for table_name, table in metadata.tables.items():
            assert {column["name"] for column in inspector.get_columns(table_name)} == set(table.c.keys())
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "r24fa0b98e6c"
    finally:
        engine.dispose()


def test_alembic_revision_downgrades_and_upgrades_on_sqlite(monkeypatch, tmp_path):
    database_path = tmp_path / "alembic.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{database_path.as_posix()}")
    config = migration_config()

    command.upgrade(config, "head")
    # Back to the original schema: every later revision must reverse cleanly.
    command.downgrade(config, "d760594bf6a4")
    engine = create_engine(f"sqlite:///{database_path.as_posix()}")
    try:
        inspector = inspect(engine)
        assert {"inventory_audit", "repricer_state", "repricer_runs", "repricer_decisions"}.isdisjoint(
            inspector.get_table_names()
        )
        assert {
            "floor_override", "order_number", "stockx_listing_id", "sale_date", "payout",
        }.isdisjoint(column["name"] for column in inspector.get_columns("inventory_units"))
    finally:
        engine.dispose()

    command.upgrade(config, "head")


def test_version_2_sqlite_database_upgrades_in_place(tmp_path):
    database_path = tmp_path / "version2.db"
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        database_schema.migrate_to_version_1(connection)
        database_schema.migrate_to_version_2(connection)
        connection.execute("PRAGMA user_version = 2")
        connection.execute(
            """
            INSERT INTO inventory_units (
                inventory_id, location, purchase_date, item_type, style_code,
                product_name, size, price_paid, total_cost, status,
                sheet_sync_status, created_at, updated_at
            ) VALUES (
                'INV-000001', 'S1', '07/21/2026', 'Footwear', 'ZZ0001-903',
                'BRAND TEST SHOE', '10', 100, 113, 'Inventory', 'synced', 'now', 'now'
            )
            """
        )
        connection.commit()
    finally:
        connection.close()

    item = InventoryRepository(database_path).get("INV-000001")

    assert (item.total_cost, item.floor_override, item.repricer_blocked) == (113.0, None, False)
    with sqlite3.connect(database_path) as connection:
        assert (
            connection.execute("PRAGMA user_version").fetchone()[0]
            == database_schema.CURRENT_SCHEMA_VERSION
        )
        assert connection.execute("SELECT COUNT(*) FROM inventory_audit").fetchone()[0] == 0
    connection.close()


def test_repricer_version_7_sqlite_database_gains_phone_schema(tmp_path):
    database_path = tmp_path / "repricer-v7.db"
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        database_schema.migrate_to_version_1(connection)
        database_schema.migrate_to_version_2(connection)
        database_schema.migrate_to_version_3(connection)
        database_schema.migrate_to_version_4(connection)
        database_schema.migrate_to_version_5(connection)
        database_schema.migrate_to_version_6(connection)
        connection.execute("ALTER TABLE repricer_runs ADD COLUMN mode TEXT NOT NULL DEFAULT 'shadow'")
        for name in ("live_status", "live_operation_id", "live_checked_at", "live_note"):
            connection.execute(f"ALTER TABLE repricer_decisions ADD COLUMN {name} TEXT")
        connection.execute("PRAGMA user_version = 7")
        connection.commit()
    finally:
        connection.close()

    database_schema.ensure_database_schema(database_path)
    with sqlite3.connect(database_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == database_schema.CURRENT_SCHEMA_VERSION
        assert {row[1] for row in connection.execute("PRAGMA table_info(inventory_units)")} >= {"receipt_reference"}
        assert connection.execute("SELECT COUNT(*) FROM phone_intake_batches").fetchone()[0] == 0
        assert {row[1] for row in connection.execute("PRAGMA table_info(repricer_runs)")} >= {"mode"}


def test_phone_version_8_sqlite_database_keeps_units_when_gaining_repricer_schema(monkeypatch, tmp_path):
    database_path = tmp_path / "phone-v8.db"
    repository = InventoryRepository(database_path)
    item, _ = repository.create_unit(
        InventoryUnitInput(
            location="S1",
            purchase_date="11/14/2026",
            item_type="Footwear",
            style_code="TEST-008",
            product_name="Phone Test Pair",
            size="10",
            price_paid=100,
            receipt_reference="0008-RECEIPT",
        ),
        source_message_id="phone-v8-upgrade",
    )
    repository.engine.dispose()
    with sqlite3.connect(database_path) as connection:
        connection.execute("ALTER TABLE repricer_runs DROP COLUMN mode")
        for name in ("live_status", "live_operation_id", "live_checked_at", "live_note"):
            connection.execute(f"ALTER TABLE repricer_decisions DROP COLUMN {name}")
        connection.execute("PRAGMA user_version = 8")
    monkeypatch.delitem(database_schema._initialized_files, database_path.resolve(), raising=False)

    upgraded = InventoryRepository(database_path)
    try:
        assert upgraded.get(item.inventory_id) == item
        with sqlite3.connect(database_path) as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == database_schema.CURRENT_SCHEMA_VERSION
            assert {row[1] for row in connection.execute("PRAGMA table_info(repricer_decisions)")} >= {
                "live_status", "live_operation_id", "live_checked_at", "live_note"
            }
    finally:
        upgraded.engine.dispose()
