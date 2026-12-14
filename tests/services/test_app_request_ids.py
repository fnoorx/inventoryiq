"""App request IDs preserve intake idempotency across supported schema versions."""

from decimal import Decimal
from io import StringIO
from pathlib import Path
import sqlite3
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest

from services import database_schema
from services.inventory_repository import (
    AppRequestConflict,
    InventoryRepository,
    InventoryUnitInput,
)
from services.inventory_service import create_inventory_unit
from tests.services.test_inventory_identity import FakeInventorySheet, inventory_header

ROOT = Path(__file__).resolve().parents[2]


def values(**changes):
    base = dict(location="S1", purchase_date="11/16/2026", item_type="Footwear",
                style_code="TEST-001", product_name="Synthetic pair", size="10",
                price_paid=Decimal("100.00"))
    base.update(changes)
    return InventoryUnitInput(**base)


def test_unit_app_request_id_is_exactly_once_and_conflicts_on_changed_details(tmp_path):
    repository = InventoryRepository(tmp_path / "bot.db")
    request_id = uuid4().hex
    first, created = repository.create_unit(values(), app_request_id=request_id)
    again, again_created = repository.create_unit(values(price_paid=Decimal("100")),
                                                  app_request_id=request_id)
    assert created is True and again_created is False
    assert again == first and first.app_request_id == request_id
    assert first.source_message_id is None
    with pytest.raises(AppRequestConflict):
        repository.create_unit(values(size="11"), app_request_id=request_id)
    with pytest.raises(AppRequestConflict):
        repository.create_unit(values(), sheet_row=7, app_request_id=request_id)
    with pytest.raises(ValueError, match="not both"):
        repository.create_unit(values(), source_message_id="m-1", app_request_id=uuid4().hex)
    for bad in ("not-a-uuid", str(uuid4()), uuid4().hex.upper(), "0" * 32):
        with pytest.raises(ValueError, match="app request UUID"):
            repository.create_unit(values(), app_request_id=bad)
    second, _ = repository.create_unit(values(), app_request_id=uuid4().hex)
    assert second.inventory_id == "INV-000002"
    assert [unit.inventory_id for unit in repository.list_units()] == ["INV-000001", "INV-000002"]


def test_source_unit_path_is_unchanged(tmp_path):
    repository = InventoryRepository(tmp_path / "bot.db")
    first, created = repository.create_unit(values(), "message-1")
    # Reusing the source key returns the existing unit, even with different details.
    again, again_created = repository.create_unit(values(size="11"), source_message_id="message-1")
    assert created and not again_created and again == first
    assert first.source_message_id == "message-1" and first.app_request_id is None


def test_inventory_service_wrapper_accepts_an_app_request_id(tmp_path):
    repository = InventoryRepository(tmp_path / "bot.db")
    sheet = FakeInventorySheet([inventory_header(with_id=True)])
    request_id = uuid4().hex
    first = create_inventory_unit(values(), app_request_id=request_id, sheet=sheet, repository=repository)
    again = create_inventory_unit(values(), app_request_id=request_id, sheet=sheet, repository=repository)
    assert first.created and not again.created
    assert again.item.inventory_id == first.item.inventory_id == "INV-000001"
    assert len(sheet.batch_updates) == 1


# Migration paths -------------------------------------------------------------

def config():
    result = Config(output_buffer=StringIO())
    result.set_main_option("script_location", str(ROOT / "migrations"))
    return result


SCAN_ROW = ("SCAN-OLD", "message-1", "attachment-1", "f" * 64, "verified", '["b"]', '{"v":1}',
            '{"n":1}', '{"m":1}', "product", "variant", "verified", '["w"]', None, 180.5, "S1",
            "07/21/2026", None, "created", "updated", None)
SCAN_COLUMNS = ("scan_id, discord_message_id, discord_attachment_id, image_sha256, state, "
                "barcode_results_json, raw_vision_json, normalized_extraction_json, market_data_json, "
                "stockx_product_id, stockx_variant_id, validation_status, warning_details_json, "
                "error_details, supplied_price, location, purchase_date, linked_inventory_id, "
                "created_at, updated_at, confirmed_at")


def insert_old_rows(connection):
    connection.execute(f"INSERT INTO label_scans ({SCAN_COLUMNS}) VALUES ({', '.join('?' * 21)})", SCAN_ROW)
    connection.execute(
        "INSERT INTO inventory_units (inventory_id, location, purchase_date, item_type, style_code, "
        "product_name, size, price_paid, total_cost, status, sheet_sync_status, discord_message_id, "
        "created_at, updated_at) VALUES ('INV-000001', 'S1', '11/01/2026', 'Footwear', 'T-1', "
        "'Synthetic', '9', 1.0, 1.13, 'Inventory', 'synced', 'message-9', 'c', 'u')")


def check_rows_and_structure(connection, *, neutral=False):
    scan_columns_sql = SCAN_COLUMNS.replace("discord_", "source_") if neutral else SCAN_COLUMNS
    prefix = "source" if neutral else "discord"
    assert connection.execute(f"SELECT {scan_columns_sql} FROM label_scans").fetchall() == [SCAN_ROW]
    assert connection.execute(
        f"SELECT {prefix}_message_id, app_request_id FROM inventory_units").fetchall() == [("message-9", None)]
    scan_columns = {row[1]: row[3] for row in connection.execute("PRAGMA table_info(label_scans)")}
    # Scan links stay required and do not gain the app purchase request columns.
    assert "app_request_id" not in scan_columns
    assert scan_columns[f"{prefix}_message_id"] == 1 and scan_columns[f"{prefix}_attachment_id"] == 1
    names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE tbl_name='label_scans'")}
    assert "label_scans_app_request_id_idx" not in names
    assert {"label_scans_message_attachment_idx", "label_scans_state_idx",
            "label_scans_scan_id_immutable"} <= names
    unit_indexes = {row[1] for row in connection.execute("PRAGMA index_list(inventory_units)")}
    assert "inventory_units_app_request_id_idx" in unit_indexes


def test_sqlite_v20_to_v21_adds_only_the_unit_columns(tmp_path):
    path = tmp_path / "v20.sqlite3"
    database_schema.ensure_database_schema(path)
    with sqlite3.connect(path) as connection:
        # Emulate the v20 shape in this disposable copy.
        connection.executescript("""
            ALTER TABLE inventory_units RENAME COLUMN source_message_id TO discord_message_id;
            ALTER TABLE label_scans RENAME COLUMN source_message_id TO discord_message_id;
            ALTER TABLE label_scans RENAME COLUMN source_attachment_id TO discord_attachment_id;
            DROP INDEX inventory_units_app_request_id_idx;
            ALTER TABLE inventory_units DROP COLUMN app_request_id;
            ALTER TABLE inventory_units DROP COLUMN app_request_fingerprint;
        """)
        insert_old_rows(connection)
        connection.execute("PRAGMA user_version = 20")
    for _ in range(2):  # A repeat check changes nothing.
        database_schema._initialized_files.clear()
        database_schema.ensure_database_schema(path)
        with sqlite3.connect(path) as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == database_schema.CURRENT_SCHEMA_VERSION
            check_rows_and_structure(connection, neutral=True)


def test_alembic_n80_to_o91_preserves_rows_and_guards_downgrade(monkeypatch, tmp_path):
    path = tmp_path / "alembic.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path.as_posix()}")
    command.upgrade(config(), "n80b6f7c54a2")
    with sqlite3.connect(path) as connection:
        insert_old_rows(connection)
    command.upgrade(config(), "o91c7a8d65b3")
    with sqlite3.connect(path) as connection:
        check_rows_and_structure(connection)
        connection.execute("UPDATE inventory_units SET app_request_id = ?", (uuid4().hex,))
    with pytest.raises(RuntimeError, match="1 inventory units"):
        command.downgrade(config(), "n80b6f7c54a2")
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "o91c7a8d65b3"
        connection.execute("UPDATE inventory_units SET app_request_id = NULL")
    command.downgrade(config(), "n80b6f7c54a2")
    with sqlite3.connect(path) as connection:
        assert connection.execute(f"SELECT {SCAN_COLUMNS} FROM label_scans").fetchall() == [SCAN_ROW]
        assert "app_request_id" not in {row[1] for row in connection.execute("PRAGMA table_info(inventory_units)")}
    command.upgrade(config(), "head")


def test_alembic_o91_postgres_sql_is_additive_and_leaves_label_scans(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://test:test@127.0.0.1/synthetic")
    cfg = config()
    command.upgrade(cfg, "n80b6f7c54a2:o91c7a8d65b3", sql=True)
    sql = cfg.output_buffer.getvalue()
    assert "ALTER TABLE inventory_units ADD COLUMN app_request_id TEXT" in sql
    assert "CREATE UNIQUE INDEX inventory_units_app_request_id_idx ON inventory_units (app_request_id)" in sql
    assert "label_scans" not in sql
    assert "DROP COLUMN" not in sql and "RENAME" not in sql


def test_alembic_o91_to_neutral_keys_preserves_every_field_and_deduplication(monkeypatch, tmp_path):
    path = tmp_path / "legacy.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path.as_posix()}")
    command.upgrade(config(), "o91c7a8d65b3")
    with sqlite3.connect(path) as connection:
        insert_old_rows(connection)
        before_unit = connection.execute("SELECT * FROM inventory_units").fetchall()
        before_scan = connection.execute("SELECT * FROM label_scans").fetchall()
    command.upgrade(config(), "head")
    command.upgrade(config(), "head")
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT * FROM inventory_units").fetchall() == before_unit
        assert connection.execute("SELECT * FROM label_scans").fetchall() == before_scan
        check_rows_and_structure(connection, neutral=True)
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO label_scans (scan_id, source_message_id, source_attachment_id, image_sha256, state, location, purchase_date, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("SCAN-DUP", "message-1", "different", "e" * 64, "received", "S1", "date", "c", "u"))
    command.downgrade(config(), "o91c7a8d65b3")
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT * FROM inventory_units").fetchall() == before_unit
        assert connection.execute("SELECT * FROM label_scans").fetchall() == before_scan


def test_neutral_keys_postgres_sql_renames_without_rebuilding(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://test:test@127.0.0.1/synthetic")
    cfg = config()
    command.upgrade(cfg, "o91c7a8d65b3:p02d8e9f76c4", sql=True)
    sql = cfg.output_buffer.getvalue()
    assert "ALTER TABLE inventory_units RENAME discord_message_id TO source_message_id" in sql
    assert "ALTER TABLE label_scans RENAME discord_message_id TO source_message_id" in sql
    assert "ALTER TABLE label_scans RENAME discord_attachment_id TO source_attachment_id" in sql
    assert "RENAME CONSTRAINT inventory_units_discord_message_id_key TO inventory_units_source_message_id_key" in sql
    assert "RENAME CONSTRAINT label_scans_discord_message_id_key TO label_scans_source_message_id_key" in sql
    assert "to_regclass('inventory_units')" in sql
    assert "DROP " not in sql and "DELETE " not in sql


def test_neutral_keys_postgres_preserves_rows_and_uniqueness(monkeypatch):
    import importlib.util
    import os
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import IntegrityError

    url = os.getenv("TEST_POSTGRES_DATABASE_URL", "").strip()
    if not url:
        pytest.skip("TEST_POSTGRES_DATABASE_URL is not configured")
    spec = importlib.util.spec_from_file_location(
        "neutral_keys_migration", ROOT / "migrations/versions/p02d8e9f76c4_neutral_intake_keys.py")
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                connection.execute(text("CREATE TEMP TABLE inventory_units (inventory_id text PRIMARY KEY, discord_message_id text UNIQUE, app_request_id text CONSTRAINT custom_app_key UNIQUE, details text) ON COMMIT DROP"))
                connection.execute(text("CREATE TEMP TABLE label_scans (scan_id text PRIMARY KEY, discord_message_id text NOT NULL UNIQUE, discord_attachment_id text NOT NULL, details text) ON COMMIT DROP"))
                connection.execute(text("INSERT INTO inventory_units VALUES ('INV-1', 'unit-message', 'request', 'unit details')"))
                connection.execute(text("INSERT INTO label_scans VALUES ('SCAN-1', 'scan-message', 'attachment', 'scan details')"))
                before_unit = connection.execute(text("SELECT * FROM inventory_units")).all()
                before_scan = connection.execute(text("SELECT * FROM label_scans")).all()
                monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
                migration.upgrade()
                assert connection.execute(text("SELECT * FROM inventory_units")).all() == before_unit
                assert connection.execute(text("SELECT * FROM label_scans")).all() == before_scan
                for table in ("inventory_units", "label_scans"):
                    columns = connection.execute(text("SELECT attname FROM pg_attribute WHERE attrelid = to_regclass(:table) AND attnum > 0 AND NOT attisdropped"), {"table": table}).scalars().all()
                    constraints = connection.execute(text("SELECT conname FROM pg_constraint WHERE conrelid = to_regclass(:table)"), {"table": table}).scalars().all()
                    indexes = connection.execute(text("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = to_regclass(:table)"), {"table": table}).scalars().all()
                    assert "source_message_id" in columns and "discord_message_id" not in columns
                    assert f"{table}_source_message_id_key" in constraints
                    assert f"{table}_discord_message_id_key" not in constraints
                    assert not any("discord_message_id" in index for index in indexes)
                    assert any(f"{table}_source_message_id_key" in index for index in indexes)
                assert "custom_app_key" in connection.execute(text("SELECT conname FROM pg_constraint WHERE conrelid = to_regclass('inventory_units')")).scalars().all()
                with pytest.raises(IntegrityError):
                    with connection.begin_nested():
                        connection.execute(text("INSERT INTO label_scans VALUES ('SCAN-2', 'scan-message', 'other', 'details')"))
                migration.downgrade()
                assert connection.execute(text("SELECT * FROM inventory_units")).all() == before_unit
                assert connection.execute(text("SELECT * FROM label_scans")).all() == before_scan
                for table in ("inventory_units", "label_scans"):
                    constraints = connection.execute(text("SELECT conname FROM pg_constraint WHERE conrelid = to_regclass(:table)"), {"table": table}).scalars().all()
                    assert f"{table}_discord_message_id_key" in constraints
                    assert f"{table}_source_message_id_key" not in constraints
            finally:
                transaction.rollback()
    finally:
        engine.dispose()
