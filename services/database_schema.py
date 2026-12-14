"""Versioned SQLite schema initialization for InventoryIQ."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import threading


CURRENT_SCHEMA_VERSION = 24
LEGACY_SOURCE_COLUMNS = (
    ("inventory_units", "discord_message_id", "source_message_id"),
    ("label_scans", "discord_message_id", "source_message_id"),
    ("label_scans", "discord_attachment_id", "source_attachment_id"),
)

_schema_lock = threading.RLock()
_initialized_files: dict[Path, tuple[int, int] | None] = {}


def ensure_database_schema(database_path: str | Path) -> None:
    path = Path(database_path)
    key = path.resolve()

    with _schema_lock:
        signature = file_identity(path)
        if signature is not None and _initialized_files.get(key) == signature:
            return

        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
            current_version = int(
                connection.execute("PRAGMA user_version").fetchone()[0]
            )
            if current_version > CURRENT_SCHEMA_VERSION:
                raise RuntimeError(
                    f"Database schema version {current_version} is newer than "
                    f"supported version {CURRENT_SCHEMA_VERSION}."
                )
            if current_version < 1:
                migrate_to_version_1(connection)
            if current_version < 2:
                migrate_to_version_2(connection)
            if current_version < 3:
                migrate_to_version_3(connection)
            if current_version < 4:
                migrate_to_version_4(connection)
            if current_version < 5:
                migrate_to_version_5(connection)
            if current_version < 6:
                migrate_to_version_6(connection)
            if current_version < 8:
                # The deployed repricer branch also used local version 7, but
                # without the phone batch table. Ensure that table exists.
                migrate_to_version_7(connection)
                migrate_to_version_8(connection)
            if current_version < 9:
                migrate_to_version_9(connection)
            if current_version < 10:
                migrate_to_version_10(connection)
            if current_version < 11:
                migrate_to_version_11(connection)
            if current_version < 12:
                migrate_to_version_12(connection)
            if current_version < 13:
                migrate_to_version_13(connection)
            if current_version < 14:
                migrate_to_version_14(connection)
            if current_version < 15:
                migrate_to_version_15(connection)
            if current_version < 16:
                migrate_to_version_16(connection)
            if current_version < 17:
                migrate_to_version_17(connection)
            if current_version < 18:
                migrate_to_version_18(connection)
            if current_version < 19:
                migrate_to_version_19(connection)
            if current_version < 20:
                migrate_to_version_20(connection)
            if current_version < 21:
                migrate_to_version_21(connection)
            if current_version < 22:
                migrate_to_version_22(connection)
            if current_version < 23:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(push_subscriptions)")}
                if columns and "category_preferences" not in columns:
                    connection.execute("ALTER TABLE push_subscriptions ADD COLUMN category_preferences TEXT")
            if current_version < 24:
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS carton_shipments (
                        shipment_id TEXT PRIMARY KEY NOT NULL,
                        carton_id TEXT NOT NULL UNIQUE REFERENCES packing_cartons(carton_id),
                        owner TEXT NOT NULL, carton_name TEXT NOT NULL, contents TEXT NOT NULL,
                        confirmed_carton TEXT NOT NULL, shipped_at TEXT NOT NULL
                    )
                """)
            if current_version < CURRENT_SCHEMA_VERSION:
                connection.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION}")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

        _initialized_files[key] = file_identity(path)


def migrate_to_version_22(connection: sqlite3.Connection) -> None:
    """Preserve historical intake keys while giving them neutral names."""
    if not connection.in_transaction:
        connection.execute("BEGIN")
    for table, old, new in LEGACY_SOURCE_COLUMNS:
        columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        if old in columns and new in columns:
            raise RuntimeError(f"Both {old} and {new} exist on {table}; refusing ambiguous migration.")
        if old in columns:
            connection.execute(f"ALTER TABLE {table} RENAME COLUMN {old} TO {new}")
        elif new not in columns:
            raise RuntimeError(f"Missing intake identifier {old} on {table}.")


def migrate_to_version_1(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS inventory_id_sequence (
            sequence_number INTEGER PRIMARY KEY AUTOINCREMENT,
            allocated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS inventory_units (
            inventory_id TEXT PRIMARY KEY,
            location TEXT NOT NULL,
            purchase_date TEXT NOT NULL,
            item_type TEXT NOT NULL,
            style_code TEXT NOT NULL,
            product_name TEXT NOT NULL,
            size TEXT NOT NULL,
            price_paid REAL NOT NULL,
            total_cost REAL NOT NULL,
            status TEXT NOT NULL,
            source_identifier TEXT NOT NULL DEFAULT '',
            stockx_product_id TEXT NOT NULL DEFAULT '',
            stockx_variant_id TEXT NOT NULL DEFAULT '',
            sheet_row INTEGER,
            sheet_sync_status TEXT NOT NULL,
            sheet_sync_error TEXT,
            source_message_id TEXT UNIQUE,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            sheet_synced_at TEXT
        );

        CREATE INDEX IF NOT EXISTS inventory_units_sheet_sync_status_idx
            ON inventory_units(sheet_sync_status);
        CREATE INDEX IF NOT EXISTS inventory_units_sheet_row_idx
            ON inventory_units(sheet_row);

        CREATE TRIGGER IF NOT EXISTS inventory_units_inventory_id_immutable
        BEFORE UPDATE OF inventory_id ON inventory_units
        WHEN NEW.inventory_id != OLD.inventory_id
        BEGIN
            SELECT RAISE(ABORT, 'inventory_id is immutable');
        END;

        CREATE TRIGGER IF NOT EXISTS inventory_sequence_no_delete
        BEFORE DELETE ON inventory_id_sequence
        BEGIN
            SELECT RAISE(ABORT, 'inventory ID allocations cannot be deleted');
        END;

        CREATE TABLE IF NOT EXISTS label_scans (
            scan_id TEXT PRIMARY KEY,
            source_message_id TEXT NOT NULL UNIQUE,
            source_attachment_id TEXT NOT NULL,
            image_sha256 TEXT NOT NULL UNIQUE,
            state TEXT NOT NULL,
            barcode_results_json TEXT NOT NULL DEFAULT '[]',
            raw_vision_json TEXT,
            normalized_extraction_json TEXT,
            market_data_json TEXT,
            stockx_product_id TEXT NOT NULL DEFAULT '',
            stockx_variant_id TEXT NOT NULL DEFAULT '',
            validation_status TEXT NOT NULL DEFAULT 'received',
            warning_details_json TEXT NOT NULL DEFAULT '[]',
            error_details TEXT,
            supplied_price REAL,
            location TEXT NOT NULL,
            purchase_date TEXT NOT NULL,
            linked_inventory_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            confirmed_at TEXT
        );

        CREATE UNIQUE INDEX IF NOT EXISTS label_scans_message_attachment_idx
            ON label_scans(source_message_id, source_attachment_id);
        CREATE INDEX IF NOT EXISTS label_scans_state_idx
            ON label_scans(state);

        CREATE TRIGGER IF NOT EXISTS label_scans_scan_id_immutable
        BEFORE UPDATE OF scan_id ON label_scans
        WHEN NEW.scan_id != OLD.scan_id
        BEGIN
            SELECT RAISE(ABORT, 'scan_id is immutable');
        END;
        """
    )
    migrate_inventory_cost_columns(connection)
    migrate_label_scan_optional_columns(connection)


def migrate_to_version_2(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS processed_stockx_orders (
            order_number TEXT PRIMARY KEY
        )
        """
    )


def migrate_to_version_3(connection: sqlite3.Connection) -> None:
    """Mirror Alembic revision 7c41e9a2b5d3 for local SQLite databases."""

    columns = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(inventory_units)").fetchall()
    }
    for name, declaration in {
        "floor_override": "NUMERIC(12, 2)",
        "repricer_blocked": "BOOLEAN NOT NULL DEFAULT 0",
        "repricer_block_reason": "TEXT",
    }.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE inventory_units ADD COLUMN {name} {declaration}")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS inventory_audit (
            audit_id TEXT PRIMARY KEY NOT NULL,
            inventory_id TEXT NOT NULL REFERENCES inventory_units(inventory_id),
            field TEXT NOT NULL,
            old_value TEXT,
            new_value TEXT,
            source TEXT NOT NULL,
            changed_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS inventory_audit_inventory_id_idx
            ON inventory_audit(inventory_id);
        """
    )


def migrate_to_version_4(connection: sqlite3.Connection) -> None:
    """Mirror Alembic revision 9e2b4c6d8a10 for local SQLite databases."""

    columns = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(inventory_units)").fetchall()
    }
    for name in ("order_number", "stockx_listing_id"):
        if name not in columns:
            connection.execute(f"ALTER TABLE inventory_units ADD COLUMN {name} TEXT")
    # SQLite cannot add a UNIQUE column, so uniqueness is a unique index.
    connection.executescript(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS inventory_units_order_number_idx
            ON inventory_units(order_number);
        CREATE UNIQUE INDEX IF NOT EXISTS inventory_units_stockx_listing_id_idx
            ON inventory_units(stockx_listing_id);
        """
    )


def migrate_to_version_5(connection: sqlite3.Connection) -> None:
    """Mirror Alembic revision c5d8e2f4a6b1 for local SQLite databases."""

    columns = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(inventory_units)").fetchall()
    }
    for name, column_type in (
        ("sale_date", "TEXT"),
        ("payout", "NUMERIC(12, 2)"),
        ("platform", "TEXT"),
        ("sheet_pending_fields", "TEXT"),
    ):
        if name not in columns:
            connection.execute(f"ALTER TABLE inventory_units ADD COLUMN {name} {column_type}")


def migrate_to_version_6(connection: sqlite3.Connection) -> None:
    """Mirror Alembic revision e3a7b9c1d2f4 for local SQLite databases."""

    columns = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(inventory_units)").fetchall()
    }
    if "identity_hold" not in columns:
        connection.execute("ALTER TABLE inventory_units ADD COLUMN identity_hold TEXT")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS repricer_state (
            name TEXT PRIMARY KEY NOT NULL,
            enabled BOOLEAN NOT NULL,
            changed_by TEXT,
            changed_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS repricer_runs (
            run_id TEXT PRIMARY KEY NOT NULL,
            "trigger" TEXT NOT NULL,
            utc_day TEXT NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            status TEXT NOT NULL,
            requests_made INTEGER NOT NULL DEFAULT '0',
            note TEXT
        );

        CREATE INDEX IF NOT EXISTS repricer_runs_utc_day_idx
            ON repricer_runs(utc_day);

        CREATE TABLE IF NOT EXISTS repricer_decisions (
            decision_id TEXT PRIMARY KEY NOT NULL,
            run_id TEXT NOT NULL REFERENCES repricer_runs(run_id),
            listing_id TEXT NOT NULL,
            inventory_id TEXT,
            inventory_type TEXT,
            style_code TEXT,
            size TEXT,
            product_name TEXT,
            current_ask NUMERIC(12, 2),
            beat_us NUMERIC(12, 2),
            lowest_ask NUMERIC(12, 2),
            highest_bid NUMERIC(12, 2),
            my_lowest_ask NUMERIC(12, 2),
            floor NUMERIC(12, 2),
            floor_kind TEXT,
            total_cost NUMERIC(12, 2),
            min_ask NUMERIC(12, 2),
            target NUMERIC(12, 2),
            proposed NUMERIC(12, 2),
            payout_check TEXT,
            stockx_payout NUMERIC(12, 2),
            formula_payout NUMERIC(12, 2),
            proposed_payout NUMERIC(12, 2),
            fee_settings TEXT,
            action TEXT NOT NULL,
            reason TEXT,
            detail TEXT,
            flagged BOOLEAN NOT NULL DEFAULT 0
        );

        CREATE INDEX IF NOT EXISTS repricer_decisions_run_id_idx
            ON repricer_decisions(run_id);
        CREATE INDEX IF NOT EXISTS repricer_decisions_listing_id_idx
            ON repricer_decisions(listing_id);
        """
    )


def migrate_to_version_7(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS phone_intake_batches (
            request_id TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            inventory_ids_json TEXT NOT NULL,
            before_snapshot_json TEXT NOT NULL,
            after_snapshot_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)


def migrate_to_version_8(connection: sqlite3.Connection) -> None:
    from services.purchase_reference_migration import saved_phone_references
    if not connection.in_transaction:
        connection.execute("BEGIN IMMEDIATE")
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(inventory_units)")}
    batches = connection.execute("SELECT payload_json, inventory_ids_json FROM phone_intake_batches").fetchall()
    unit_query = "SELECT inventory_id, receipt_reference FROM inventory_units" if "receipt_reference" in columns else "SELECT inventory_id, '' FROM inventory_units"
    references = saved_phone_references(batches, connection.execute(unit_query).fetchall())
    if "receipt_reference" not in columns:
        connection.execute("ALTER TABLE inventory_units ADD COLUMN receipt_reference TEXT NOT NULL DEFAULT ''")
    for inventory_id, reference in references:
        connection.execute("UPDATE inventory_units SET receipt_reference = ? WHERE inventory_id = ? AND receipt_reference = ''", (reference, inventory_id))


def migrate_to_version_9(connection: sqlite3.Connection) -> None:
    """Add guarded repricer fields to either historical SQLite v7/v8 path."""
    run_columns = {row["name"] for row in connection.execute("PRAGMA table_info(repricer_runs)")}
    if "mode" not in run_columns:
        connection.execute("ALTER TABLE repricer_runs ADD COLUMN mode TEXT NOT NULL DEFAULT 'shadow'")
    existing = {row["name"] for row in connection.execute("PRAGMA table_info(repricer_decisions)")}
    for name in ("live_status", "live_operation_id", "live_checked_at", "live_note"):
        if name not in existing:
            connection.execute(f"ALTER TABLE repricer_decisions ADD COLUMN {name} TEXT")


def migrate_to_version_10(connection: sqlite3.Connection) -> None:
    """Create the isolated activity stream; existing business rows are untouched."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS activity_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_key TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL,
            status TEXT NOT NULL,
            severity TEXT NOT NULL,
            title TEXT NOT NULL,
            summary TEXT NOT NULL,
            detail TEXT,
            action_url TEXT,
            occurred_at TEXT NOT NULL,
            read_at TEXT
        )
        """
    )


def migrate_to_version_11(connection: sqlite3.Connection) -> None:
    """Claim InventoryIQ schedule slots without changing existing business rows."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS app_job_runs (
            slot_id TEXT PRIMARY KEY,
            job_name TEXT NOT NULL,
            state TEXT NOT NULL,
            claimed_at TEXT NOT NULL,
            finished_at TEXT,
            status TEXT,
            summary TEXT,
            detail TEXT,
            error_type TEXT
        )
        """
    )


def migrate_to_version_12(connection: sqlite3.Connection) -> None:
    """Device consent only; no inventory values or existing rows are changed."""
    connection.execute("""
        CREATE TABLE IF NOT EXISTS push_subscriptions (
            id TEXT PRIMARY KEY NOT NULL,
            endpoint TEXT NOT NULL UNIQUE,
            owner TEXT NOT NULL,
            p256dh TEXT NOT NULL,
            auth TEXT NOT NULL,
            active BOOLEAN NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    connection.execute("CREATE INDEX IF NOT EXISTS push_subscriptions_owner_idx ON push_subscriptions(owner)")


def migrate_to_version_13(connection: sqlite3.Connection) -> None:
    """Delivery intent only; no dispatch, backfill or existing row changes."""
    connection.execute("""
        CREATE TABLE IF NOT EXISTS push_deliveries (
            event_id INTEGER NOT NULL REFERENCES activity_events(id),
            subscription_id TEXT NOT NULL REFERENCES push_subscriptions(id),
            owner TEXT NOT NULL,
            subscription_version TEXT NOT NULL,
            state TEXT NOT NULL,
            attempts INTEGER NOT NULL,
            available_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            status_code INTEGER,
            PRIMARY KEY (event_id, subscription_id)
        )
    """)
    connection.execute("""CREATE INDEX IF NOT EXISTS push_deliveries_due_idx
                          ON push_deliveries(owner, state, available_at)""")


def migrate_to_version_14(connection: sqlite3.Connection) -> None:
    """Add bounded source research history without changing existing records."""
    connection.execute("""
        CREATE TABLE IF NOT EXISTS source_scan_history (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT NOT NULL UNIQUE,
            source TEXT NOT NULL,
            category TEXT,
            status TEXT NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            result_json TEXT
        )
    """)
    connection.execute("CREATE INDEX IF NOT EXISTS source_scan_history_source_idx ON source_scan_history(source, sequence)")


def migrate_to_version_15(connection: sqlite3.Connection) -> None:
    """Existing devices retain actionable alerts only until explicit opt-in."""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(push_subscriptions)")}
    if not columns:
        migrate_to_version_12(connection)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(push_subscriptions)")}
    if "routine_enabled" not in columns:
        connection.execute("ALTER TABLE push_subscriptions ADD COLUMN routine_enabled BOOLEAN NOT NULL DEFAULT 0")


def migrate_to_version_16(connection: sqlite3.Connection) -> None:
    """Add carton assignments without changing inventory or existing records."""
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS packing_cartons (
            carton_id TEXT PRIMARY KEY,
            create_request_id TEXT NOT NULL UNIQUE,
            owner TEXT NOT NULL,
            label TEXT NOT NULL,
            state TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS packing_items (
            assignment_id TEXT PRIMARY KEY,
            carton_id TEXT NOT NULL REFERENCES packing_cartons(carton_id),
            inventory_id TEXT NOT NULL REFERENCES inventory_units(inventory_id),
            pack_request_id TEXT NOT NULL UNIQUE,
            owner TEXT NOT NULL,
            state TEXT NOT NULL,
            packed_at TEXT NOT NULL,
            unpacked_at TEXT
        );
        CREATE INDEX IF NOT EXISTS packing_items_carton_idx
            ON packing_items(carton_id);
        CREATE UNIQUE INDEX IF NOT EXISTS packing_items_one_active_unit_idx
            ON packing_items(inventory_id) WHERE state = 'packed';
    """)


def migrate_to_version_17(connection: sqlite3.Connection) -> None:
    """Add exact app sale records without changing existing inventory values."""
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS app_sales (
            sale_id TEXT PRIMARY KEY,
            request_id TEXT NOT NULL UNIQUE,
            owner TEXT NOT NULL,
            channel TEXT NOT NULL,
            state TEXT NOT NULL,
            sold_at TEXT NOT NULL,
            item_price TEXT NOT NULL,
            net_received TEXT,
            platform_fee TEXT,
            processing_fee TEXT,
            shipping_charged TEXT,
            postage_paid TEXT,
            sales_tax TEXT,
            profit TEXT,
            mirror_state TEXT NOT NULL,
            review_fingerprint TEXT NOT NULL,
            old_values_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS app_sale_items (
            sale_id TEXT PRIMARY KEY REFERENCES app_sales(sale_id),
            inventory_id TEXT NOT NULL UNIQUE REFERENCES inventory_units(inventory_id)
        );
    """)


def migrate_inventory_cost_columns(connection: sqlite3.Connection) -> None:
    columns = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(inventory_units)").fetchall()
    }
    if "cost" in columns and "price_paid" not in columns:
        connection.execute("ALTER TABLE inventory_units RENAME COLUMN cost TO price_paid")
        columns.remove("cost")
        columns.add("price_paid")
    if "total_cost" not in columns:
        connection.execute("ALTER TABLE inventory_units ADD COLUMN total_cost REAL")
    connection.execute(
        """
        UPDATE inventory_units
        SET total_cost = ROUND(price_paid * 1.13, 2)
        WHERE total_cost IS NULL
        """
    )


def migrate_label_scan_optional_columns(connection: sqlite3.Connection) -> None:
    columns = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(label_scans)").fetchall()
    }
    for name, declaration in {
        "market_data_json": "TEXT",
        "confirmed_at": "TEXT",
    }.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE label_scans ADD COLUMN {name} {declaration}")


def file_identity(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_dev, stat.st_ino


def migrate_to_version_18(connection: sqlite3.Connection) -> None:
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS app_shipments (
            shipment_id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE,
            owner TEXT NOT NULL, sale_id TEXT NOT NULL REFERENCES app_sales(sale_id),
            carton_id TEXT NOT NULL REFERENCES packing_cartons(carton_id),
            inventory_id TEXT NOT NULL REFERENCES inventory_units(inventory_id),
            state TEXT NOT NULL, carrier TEXT, service TEXT, tracking TEXT,
            review_fingerprint TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS app_shipments_one_active_unit_idx
        ON app_shipments(inventory_id) WHERE state != 'failed';
    """)


def migrate_to_version_19(connection: sqlite3.Connection) -> None:
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS repricer_app_controls (
            name TEXT PRIMARY KEY, value TEXT NOT NULL, version INTEGER NOT NULL,
            request_id TEXT NOT NULL, changed_by TEXT NOT NULL, changed_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS repricer_control_changes (
            request_id TEXT PRIMARY KEY, name TEXT NOT NULL, old_value TEXT NOT NULL,
            new_value TEXT NOT NULL, old_version INTEGER NOT NULL, new_version INTEGER NOT NULL,
            changed_by TEXT NOT NULL, changed_at TEXT NOT NULL
        );
    """)


def migrate_to_version_20(connection: sqlite3.Connection) -> None:
    """Let a cancelled app sale release its unit for a later sale.

    SQLite cannot drop the column-level UNIQUE on inventory_id, so the table is
    rebuilt. A released item keeps its history row; only items with no
    released_at still claim the unit, enforced by a partial unique index.
    Cancelled sales are backfilled with their own created_at, never a clock.
    """
    columns = {row[1] for row in connection.execute("PRAGMA table_info(app_sale_items)")}
    if "released_at" not in columns:
        if not connection.in_transaction:
            connection.execute("BEGIN")
        before = connection.execute(
            "SELECT sale_id, inventory_id FROM app_sale_items ORDER BY sale_id").fetchall()
        connection.execute("""
            CREATE TABLE app_sale_items_v20 (
                sale_id TEXT PRIMARY KEY REFERENCES app_sales(sale_id),
                inventory_id TEXT NOT NULL REFERENCES inventory_units(inventory_id),
                released_at TEXT
            )""")
        if before:
            # Skipped when empty: some synthetic copies lack the parent tables.
            connection.execute("""
                INSERT INTO app_sale_items_v20 (sale_id, inventory_id, released_at)
                SELECT items.sale_id, items.inventory_id,
                       CASE WHEN sales.state = 'cancelled' THEN sales.created_at END
                FROM app_sale_items AS items
                LEFT JOIN app_sales AS sales ON sales.sale_id = items.sale_id""")
        after = connection.execute(
            "SELECT sale_id, inventory_id FROM app_sale_items_v20 ORDER BY sale_id").fetchall()
        if [tuple(row) for row in after] != [tuple(row) for row in before]:
            raise RuntimeError("app_sale_items rebuild did not copy every row exactly.")
        connection.execute("DROP TABLE app_sale_items")
        connection.execute("ALTER TABLE app_sale_items_v20 RENAME TO app_sale_items")
    connection.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS app_sale_items_active_unit_idx
        ON app_sale_items(inventory_id) WHERE released_at IS NULL""")


def migrate_to_version_21(connection: sqlite3.Connection) -> None:
    """Give inventory units an optional app request ID beside the source ID.

    The existing source key retains its uniqueness and values.
    label_scans is unchanged; the app has no label-photo intake.
    """
    if not connection.in_transaction:
        connection.execute("BEGIN")
    # Synthetic partial copies may lack the table; real databases have it.
    unit_columns = {row[1] for row in connection.execute("PRAGMA table_info(inventory_units)")}
    if unit_columns:
        for name in ("app_request_id", "app_request_fingerprint"):
            if name not in unit_columns:
                connection.execute(f"ALTER TABLE inventory_units ADD COLUMN {name} TEXT")
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS inventory_units_app_request_id_idx "
            "ON inventory_units(app_request_id)")
