"""Export a consistent, read-only production snapshot; never start the bot.

The reviewed launcher sends this file to the existing deployed container as
its command. The container's normal entry point is replaced, not started.
Only the destination backup object is written. No application rows are logged.
"""

import gzip
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone


def export_snapshot(engine, *, key, bucket, s3, sheet_reader=None):
    from sqlalchemy import inspect, text

    if not re.fullmatch(r"database-backups/phone-rehearsal-[0-9TZ-]+/source\.json\.gz", key):
        raise ValueError("A unique phone rehearsal backup key is required.")
    payload = {"format": 1, "exported_at": datetime.now(timezone.utc).isoformat(), "tables": {}, "sequences": []}
    # PostgreSQL enforces the read-only restriction for the entire snapshot.
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as connection:
        with connection.begin():
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            connection.exec_driver_sql("SET LOCAL statement_timeout = '120s'")
            inspector = inspect(connection)
            quote = connection.dialect.identifier_preparer.quote
            tables = sorted(inspector.get_table_names(schema="public"))
            for name in tables:
                columns = [column["name"] for column in inspector.get_columns(name, schema="public")]
                # Keep PostgreSQL's exact decimal/date JSON text, without an
                # intermediate float conversion. Local import validates types.
                rows = sorted(connection.execute(text(
                    f"SELECT row_to_json(t)::text FROM public.{quote(name)} AS t"
                )).scalars())
                payload["tables"][name] = {"columns": columns, "rows": rows}
                for column in columns:
                    sequence = connection.execute(text("SELECT pg_get_serial_sequence(:table, :column)"),
                        {"table": "public." + quote(name), "column": column}).scalar()
                    if sequence:
                        state = connection.exec_driver_sql(f"SELECT last_value, is_called FROM {sequence}").one()
                        payload["sequences"].append({"table": name, "column": column,
                            "last_value": state.last_value, "is_called": state.is_called})
            payload["tls"] = connection.exec_driver_sql(
                "SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()"
            ).scalar_one()
            if not payload["tls"]:
                raise ValueError("The production export requires TLS.")
    if sheet_reader is not None:
        payload["workbook"] = sheet_reader()
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    compressed = gzip.compress(raw)
    digest = hashlib.sha256(compressed).hexdigest()
    s3.put_object(Bucket=bucket, Key=key, Body=compressed, ServerSideEncryption="AES256", IfNoneMatch="*",
                  ContentType="application/gzip", Metadata={"sha256": digest})
    return {"key": key, "sha256": digest, "exported_at": payload["exported_at"],
            "counts": {name: len(table["rows"]) for name, table in payload["tables"].items()},
            "tls": payload["tls"]}


def read_workbook():
    """Use a Google-enforced read-only scope, independent of the bot client."""
    import gspread
    from google.oauth2.service_account import Credentials
    from services.credentials import _read_secret

    values = _read_secret(os.environ["APPLICATION_SECRET_ARN"])
    names = ("type", "project_id", "private_key_id", "private_key", "client_email", "client_id",
             "auth_uri", "token_uri", "auth_provider_x509_cert_url", "client_x509_cert_url")
    info = {name: values.get("GOOGLE_CREDS_" + name.upper(), "") for name in names}
    info["private_key"] = info["private_key"].replace("\\n", "\n")
    credentials = Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"])
    book = gspread.authorize(credentials).open_by_key(values["SHEET_ID"])
    tabs, formulas = {}, {}
    worksheets = book.worksheets()
    started = datetime.now(timezone.utc).isoformat()
    for tab in worksheets:
        tabs[tab.title] = tab.get_all_values()
        formulas[tab.title] = tab.get_all_values(value_render_option="FORMULA")
    for tab in worksheets:
        if tab.get_all_values() != tabs[tab.title]:
            raise ValueError("The source workbook changed during its read. Retry the export.")
    for required in ("Sales", "Sales by Other", "ITEMS ON HOLD"):
        if required not in tabs:
            raise ValueError("The source workbook is missing a required tab.")
    return {"read_started_at": started, "read_at": datetime.now(timezone.utc).isoformat(),
            "tabs": tabs, "formulas": formulas, "unchanged_on_reread": True}


def main():
    import boto3
    from services.credentials import configure_aws_database
    from services.database import create_engine_for_url

    key = sys.argv[1]
    configure_aws_database()
    engine = create_engine_for_url(os.environ["DATABASE_URL"])
    try:
        result = export_snapshot(engine, key=key, bucket=os.environ["DEPLOYMENT_BUCKET"],
                                 s3=boto3.client("s3", region_name="ca-central-1"), sheet_reader=read_workbook)
        print(json.dumps(result), flush=True)
    finally:
        engine.dispose()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"Read-only rehearsal export failed ({type(error).__name__}).", flush=True)
        raise SystemExit(1) from None
