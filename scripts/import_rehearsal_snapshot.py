"""Create a new local-only rehearsal from a read-only source archive.

The source archive is retained unchanged. Existing databases and directories
are refused; neither production URLs nor an overwrite mode are supported.
"""
from __future__ import annotations

import argparse
from decimal import Decimal
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
from uuid import uuid4


def read_archive(path, expected_sha256):
    compressed = Path(path).read_bytes()
    digest = hashlib.sha256(compressed).hexdigest()
    if not re.fullmatch(r"[a-f0-9]{64}", expected_sha256 or "") or digest != expected_sha256:
        raise ValueError("The archive does not match the independently recorded export SHA256.")
    payload = json.loads(gzip.decompress(compressed))
    if payload.get("format") != 1 or payload.get("tls") is not True or not isinstance(payload.get("tables"), dict):
        raise ValueError("Supply the verified TLS production snapshot archive.")
    for name in ("inventory_units", "inventory_id_sequence", "alembic_version"):
        if name not in payload["tables"]:
            raise ValueError("The source snapshot is incomplete.")
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    known = {revision.revision for revision in ScriptDirectory.from_config(config).walk_revisions()}
    versions = decoded_rows(payload["tables"]["alembic_version"])
    if len(versions) != 1 or set(versions[0]) != {"version_num"} or versions[0]["version_num"] not in known:
        raise ValueError("The source migration revision has not been reviewed.")
    tabs = payload.get("workbook", {}).get("tabs", {})
    for name in ("Sales", "Sales by Other", "ITEMS ON HOLD"):
        if not isinstance(tabs.get(name), list) or not tabs[name]:
            raise ValueError("The copied workbook is missing a required tab.")
    return payload, digest


def decoded_rows(table):
    rows = [json.loads(row, parse_float=Decimal) for row in table["rows"]]
    if any(not isinstance(row, dict) or set(row) != set(table["columns"]) for row in rows):
        raise ValueError("Source columns and rows disagree.")
    return rows


def canonical(value):
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float, Decimal)):
        return {"number": str(Decimal(str(value)).normalize())}
    return value


def copy_tables(connection, payload):
    """Validate every source column, copy all records, then compare all fields."""
    from sqlalchemy import inspect, select
    from services.database_schema import LEGACY_SOURCE_COLUMNS
    from services.database_tables import metadata
    source = payload["tables"]
    unknown = set(source) - set(metadata.tables) - {"alembic_version"}
    if unknown:
        raise ValueError(f"Unrecognized source tables: {', '.join(sorted(unknown))}. Copy stopped.")
    inspector = inspect(connection)
    counts = {}
    # Retained archives predate the neutral intake-key names. These are the
    # only reviewed schema aliases; the archive itself is never modified.
    legacy_columns = {}
    for table_name, old, new in LEGACY_SOURCE_COLUMNS:
        legacy_columns.setdefault(table_name, {})[old] = new
    for table in metadata.sorted_tables:
        if table.name not in source:
            continue
        snapshot = source[table.name]
        source_columns = snapshot["columns"]
        if len(source_columns) != len(set(source_columns)):
            raise ValueError(f"Duplicate source columns in {table.name}. Copy stopped.")
        aliases = legacy_columns.get(table.name, {})
        if any(old in source_columns and new in source_columns for old, new in aliases.items()):
            raise ValueError(f"Ambiguous source columns in {table.name}. Copy stopped.")
        columns = {aliases.get(name, name) for name in source_columns}
        actual_columns = {column["name"] for column in inspector.get_columns(table.name)}
        if not columns <= actual_columns:
            raise ValueError(f"Unrecognized source columns in {table.name}. Copy stopped.")
        if connection.execute(select(table).limit(1)).first() is not None:
            raise ValueError(f"Destination {table.name} is not empty.")
        rows = [{aliases.get(key, key): value for key, value in row.items()}
                for row in decoded_rows(snapshot)]
        if rows:
            connection.execute(table.insert(), rows)
        saved = [dict(row) for row in connection.execute(select(table)).mappings()]
        # Compare every original value, ignoring only newly added columns.
        def normalized(records):
            return sorted(json.dumps({key: canonical(row[key]) for key in sorted(columns)},
                                     sort_keys=True, separators=(",", ":")) for row in records)
        if normalized(rows) != normalized(saved):
            raise ValueError(f"Whole-table verification failed for {table.name}.")
        counts[table.name] = len(rows)
    return counts


def create_copy(archive, directory, database_url, expected_sha256):
    from sqlalchemy import create_engine, text
    from mobile_app.rehearsal import (rehearsal_url, prepare_environment, ensure_database,
                                      migrate, RehearsalGuards)

    payload, digest = read_archive(archive, expected_sha256)
    copy_id = uuid4().hex
    url = rehearsal_url(database_url)
    root = Path(__file__).resolve().parents[1] / "mobile_app" / ".local" / "copies"
    supplied, directory = Path(directory).absolute(), Path(directory).resolve()
    if supplied != directory or directory.parent != root.resolve() or directory.exists():
        raise ValueError("Choose a new direct child of mobile_app/.local/copies.")
    prepare_environment(url)
    guards = RehearsalGuards().install()
    try:
        if not ensure_database(url):
            raise ValueError("The destination rehearsal database already exists. Choose a new name.")
        migrate(url)
        engine = create_engine(url)
        try:
            with engine.begin() as connection:
                counts = copy_tables(connection, payload)
                # Every serial/identity column, including audit and repricer IDs,
                # must allocate above copied records rather than colliding.
                from sqlalchemy import inspect
                inspector = inspect(connection)
                quote = connection.dialect.identifier_preparer.quote
                source_sequences = {(item["table"], item["column"]): item for item in payload.get("sequences", [])}
                for table in inspector.get_table_names():
                    for column in inspector.get_columns(table):
                        sequence = connection.execute(text("SELECT pg_get_serial_sequence(:table, :column)"),
                                                      {"table": table, "column": column["name"]}).scalar()
                        if sequence:
                            highest = connection.exec_driver_sql(
                                f'SELECT max({quote(column["name"])}) FROM {quote(table)}').scalar()
                            original = source_sequences.get((table, column["name"]))
                            if original is not None:
                                value, called = original["last_value"], original["is_called"]
                                if not isinstance(value, int) or not isinstance(called, bool) or (highest is not None and value < highest):
                                    raise ValueError("The copied sequence state is inconsistent.")
                            elif table in payload["tables"]:
                                raise ValueError("The source sequence state is missing.")
                            else:
                                continue
                            connection.execute(text("SELECT setval(CAST(:sequence AS regclass), :highest, :called)"),
                                               {"sequence": sequence, "highest": value, "called": called})
                from services.activity_events import record_activity
                record_activity(connection, event_key="rehearsal.copy:" + copy_id, kind="rehearsal.copy",
                    status="completed", severity="info", title="Working copy prepared",
                    summary="Production snapshot copied and verified. All testing stays in this local copy.",
                    detail=json.dumps({"copy_id": copy_id, "source_sha256": digest}), action_url="/stock")
        finally:
            engine.dispose()
        directory.mkdir(parents=True)
        # The untouched archive contains all original rows, schema column lists,
        # all workbook tabs and formulas. Working Sheets are evaluated values.
        with (directory / "source.json.gz").open("xb") as output:
            output.write(Path(archive).read_bytes())
        tabs = payload["workbook"]["tabs"]
        with (directory / "sheet.json").open("x", encoding="utf-8") as output:
            json.dump({name: tabs[name] for name in ("Sales", "Sales by Other", "ITEMS ON HOLD")}, output)
        manifest = {"copy_id": copy_id, "source_sha256": digest, "source_exported_at": payload["exported_at"],
                    "sheet_read_at": payload["workbook"]["read_at"], "counts": counts,
                    "database_name": url.database, "source_revision": decoded_rows(payload["tables"]["alembic_version"]),
                    "schema_note": "Source revision retained in archive; only the new local database was migrated.",
                    "snapshot_note": "Database and workbook were read separately; workbook values matched a second read.",
                    "production_writes": False, "live_provider_writes": False}
        with (directory / "copy-manifest.json").open("x", encoding="utf-8") as output:
            json.dump(manifest, output, indent=2)
        return manifest
    finally:
        guards.uninstall()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True)
    parser.add_argument("--directory", required=True)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--sha256", required=True, help="The independently recorded export SHA256")
    args = parser.parse_args()
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    try:
        print(json.dumps(create_copy(args.archive, args.directory, args.database_url, args.sha256), indent=2))
    except Exception as error:
        # A failed new local DB is retained for diagnosis; never drop data here.
        parser.exit(1, f"Copy preparation stopped ({type(error).__name__}): {error}\n")


if __name__ == "__main__":
    main()
