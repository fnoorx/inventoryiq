"""Additive local SQLite carton schema leaves existing units unchanged."""

import sqlite3

from services.database_schema import CURRENT_SCHEMA_VERSION, ensure_database_schema


def test_v15_to_v16_adds_only_empty_carton_tables(tmp_path):
    path = tmp_path / "synthetic-v15.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE inventory_units (inventory_id TEXT PRIMARY KEY, product_name TEXT, discord_message_id TEXT UNIQUE)")
        connection.execute("INSERT INTO inventory_units (inventory_id, product_name, discord_message_id) VALUES (?, ?, ?)",
                           ("INV-000001", "Synthetic old unit", "legacy-unit"))
        connection.execute("CREATE TABLE label_scans (scan_id TEXT PRIMARY KEY, discord_message_id TEXT NOT NULL UNIQUE, discord_attachment_id TEXT NOT NULL)")
        connection.execute("PRAGMA user_version = 15")
    ensure_database_schema(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert connection.execute("SELECT inventory_id, product_name FROM inventory_units").fetchall() == [
            ("INV-000001", "Synthetic old unit")]
        assert connection.execute("SELECT count(*) FROM packing_cartons").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM packing_items").fetchone()[0] == 0
        index = connection.execute("SELECT sql FROM sqlite_master WHERE name = ?",
                                   ("packing_items_one_active_unit_idx",)).fetchone()[0]
        assert "UNIQUE INDEX" in index and "WHERE state = 'packed'" in index
    ensure_database_schema(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT inventory_id, product_name FROM inventory_units").fetchall() == [
            ("INV-000001", "Synthetic old unit")]
