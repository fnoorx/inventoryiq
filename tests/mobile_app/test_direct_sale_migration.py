"""The sale schema is additive on both local SQLite migration paths."""

import sqlite3

from alembic import command
from alembic.config import Config

from services.database_schema import CURRENT_SCHEMA_VERSION, ensure_database_schema


def test_sqlite_v16_to_v17_preserves_old_unit_and_adds_empty_sale_tables(tmp_path):
    path = tmp_path / "synthetic-v16.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE inventory_units (inventory_id TEXT PRIMARY KEY, product_name TEXT, discord_message_id TEXT UNIQUE)")
        connection.execute("INSERT INTO inventory_units (inventory_id, product_name, discord_message_id) VALUES (?, ?, ?)",
                           ("INV-000001", "Synthetic old unit", "legacy-unit"))
        connection.execute("CREATE TABLE label_scans (scan_id TEXT PRIMARY KEY, discord_message_id TEXT NOT NULL UNIQUE, discord_attachment_id TEXT NOT NULL)")
        connection.execute("PRAGMA user_version = 16")
    ensure_database_schema(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert connection.execute("SELECT inventory_id, product_name FROM inventory_units").fetchall() == [
            ("INV-000001", "Synthetic old unit")]
        assert connection.execute("SELECT COUNT(*) FROM app_sales").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM app_sale_items").fetchone()[0] == 0
    ensure_database_schema(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT inventory_id, product_name FROM inventory_units").fetchall() == [
            ("INV-000001", "Synthetic old unit")]


def test_alembic_j46_to_k57_adds_only_sale_tables(monkeypatch, tmp_path):
    path = tmp_path / "alembic-sale.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path.as_posix()}")
    config = Config()
    # The test is under a random pytest temp directory, so use repository root.
    from pathlib import Path
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "migrations"))
    command.upgrade(config, "j46d2b3e10c8")
    with sqlite3.connect(path) as connection:
        before = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    command.upgrade(config, "k57e3c4f21d9")
    with sqlite3.connect(path) as connection:
        after = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert after - before == {"app_sales", "app_sale_items"}
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "k57e3c4f21d9"
