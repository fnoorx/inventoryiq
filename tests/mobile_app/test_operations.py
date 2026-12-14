"""Synthetic existing ledgers: requests read only and never invoke job services."""

import sqlite3

import pytest
from sqlalchemy import create_engine, event, text

from mobile_app.business_auth import protect_business
from mobile_app.operations import OperationsBrowser
from mobile_app.preview_auth import protect_preview
from mobile_app.server import create_app
from mobile_app.stock import sqlite_reader


@pytest.fixture
def operations(tmp_path):
    path = tmp_path / "operations.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE inventory_units (inventory_id TEXT PRIMARY KEY, sheet_sync_status TEXT, sheet_sync_error TEXT)")
        db.executemany("INSERT INTO inventory_units VALUES (?, ?, ?)", [
            ("INV-000001", "synced", None), ("INV-000002", "pending", None),
            ("INV-000003", "retry_pending", "SECRET provider token"),
            ("INV-000004", None, None), ("INV-000005", "SECRET unusual status", None),
        ])
        db.execute("CREATE TABLE repricer_state (name TEXT PRIMARY KEY, enabled BOOLEAN, changed_at TEXT, changed_by TEXT)")
        db.execute("INSERT INTO repricer_state VALUES ('repricer',0,'2026-11-14T12:00:00+00:00','SECRET user')")
        db.execute("CREATE TABLE repricer_runs (run_id TEXT PRIMARY KEY, started_at TEXT, finished_at TEXT, status TEXT, mode TEXT, requests_made INTEGER, note TEXT)")
        for index in range(12):
            db.execute("INSERT INTO repricer_runs VALUES (?,? ,NULL,'completed','shadow',3,'SECRET failure note')",
                       (f"{index:032x}", f"2026-11-14T{index:02d}:00:00+00:00"))
        db.execute("CREATE TABLE repricer_decisions (run_id TEXT, action TEXT, flagged BOOLEAN, live_status TEXT, detail TEXT)")
        db.executemany("INSERT INTO repricer_decisions VALUES (?,?,?,?,?)", [
            (f"{11:032x}", "would_lower", 0, None, "SECRET decision"),
            (f"{11:032x}", "hold", 1, "uncertain", "SECRET decision"),
        ])
    reader = sqlite_reader(path)
    yield path, OperationsBrowser(reader.engine)
    reader.engine.dispose()


def dump(path):
    with sqlite3.connect(path) as db:
        return list(db.iterdump())


def test_existing_status_and_bounded_reports_are_read_only_and_redacted(operations):
    path, browser = operations
    before = dump(path)
    statements = []
    event.listen(browser.engine, "before_cursor_execute", lambda conn, cursor, statement, params, context, many: statements.append(statement))
    result = browser.snapshot()
    assert result["read_only"] is True
    assert result["captured_at"].endswith("+00:00")
    assert result["sheet_sync"] == {"available": True, "counts": {
        "synced": 1, "pending": 1, "retry_pending": 1, "unknown": 2,
    }, "pending_ids": ["INV-000002", "INV-000003", "INV-000004", "INV-000005"], "more_pending": False}
    assert result["repricer"]["enabled"] is False
    runs = result["repricer"]["runs"]
    assert len(runs) == 10
    assert runs[0]["run_id"] == f"{11:032x}"
    assert runs[0]["report"] == {"decisions": 2, "would_lower": 1, "held": 1, "flagged": 1, "unresolved_live": 1}
    assert runs[-1]["run_id"] == f"{2:032x}"
    assert "SECRET" not in str(result)
    assert not any(statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "CREATE", "ALTER")) for statement in statements)
    assert dump(path) == before
    with browser.engine.begin() as connection, pytest.raises(Exception):
        connection.execute(text("UPDATE inventory_units SET sheet_sync_status='synced'"))


def test_old_schema_unknown_sections_never_imply_empty_or_zero(tmp_path):
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE inventory_units (inventory_id TEXT PRIMARY KEY)")
    reader = sqlite_reader(path)
    try:
        before = dump(path)
        result = OperationsBrowser(reader.engine).snapshot()
        assert result["sheet_sync"]["available"] is False
        assert result["repricer"]["available"] is False
        assert "counts" not in result["sheet_sync"]
        assert "runs" not in result["repricer"]
        assert dump(path) == before
    finally:
        reader.engine.dispose()


def test_pooled_sqlite_reader_guards_transaction_then_restores_unrelated_writes(operations):
    path, _ = operations
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    browser = OperationsBrowser(engine)
    try:
        with browser._read() as connection:
            assert connection.scalar(text("PRAGMA query_only")) == 1
            with pytest.raises(Exception):
                connection.execute(text("UPDATE inventory_units SET sheet_sync_status='synced'"))
        with engine.begin() as connection:
            assert connection.scalar(text("PRAGMA query_only")) == 0
            connection.execute(text("INSERT INTO inventory_units VALUES ('INV-999999','pending',NULL)"))
        assert browser.snapshot()["sheet_sync"]["counts"]["pending"] == 2
    finally:
        engine.dispose()


def test_empty_existing_ledgers_are_distinct_from_unavailable_and_older_report(operations):
    path, browser = operations
    # A separate minimal old database has a valid run log but no decision table.
    old_path = path.parent / "old-repricer.sqlite3"
    with sqlite3.connect(old_path) as db:
        db.execute("CREATE TABLE inventory_units (inventory_id TEXT PRIMARY KEY, sheet_sync_status TEXT)")
        db.execute("CREATE TABLE repricer_state (name TEXT PRIMARY KEY, enabled BOOLEAN, changed_at TEXT)")
        db.execute("CREATE TABLE repricer_runs (run_id TEXT PRIMARY KEY, started_at TEXT, finished_at TEXT, status TEXT, mode TEXT, requests_made INTEGER)")
    reader = sqlite_reader(old_path)
    try:
        browser = OperationsBrowser(reader.engine)
        empty = browser.snapshot()
        assert empty["sheet_sync"]["available"] is True
        assert sum(empty["sheet_sync"]["counts"].values()) == 0
        assert empty["repricer"] == {"available": True, "enabled": True, "changed_at": None, "runs": []}
        with sqlite3.connect(old_path) as db:
            db.execute("INSERT INTO repricer_runs VALUES ('SECRET','2026-11-14T12:00:00',NULL,'SECRET','SECRET',-1)")
        row = browser.snapshot()["repricer"]["runs"][0]
        assert row == {"run_id": None, "started_at": None, "finished_at": None,
                       "status": "unknown", "mode": "unknown", "requests_made": None, "report": None}
    finally:
        reader.engine.dispose()


def test_sync_id_list_is_bounded_and_never_includes_unsafe_identity(operations):
    path, browser = operations
    with sqlite3.connect(path) as db:
        db.executemany("INSERT INTO inventory_units VALUES (?, 'pending', NULL)", [(f"INV-{index:06d}",) for index in range(6, 40)])
        db.execute("INSERT INTO inventory_units VALUES ('<script>SECRET</script>','pending',NULL)")
    result = browser.snapshot()["sheet_sync"]
    assert len(result["pending_ids"]) <= 20
    assert result["more_pending"] is True
    assert all(value.startswith("INV-") for value in result["pending_ids"])
    assert "SECRET" not in str(result)


def test_api_requires_business_login_and_has_no_write_or_query_controls(operations):
    path, browser = operations
    app = create_app(operations_browser=browser, inventory_mode="business_readonly")
    protect_business(app, origin="https://inventory.example", issuer="https://cognito-idp.ca-central-1.amazonaws.com/ca-central-1_Test",
        client_id="ExampleClient123", allowed_emails=["owner@example.com"], session_key="x" * 64)
    client = app.test_client()
    assert client.get("/api/operations").status_code == 401
    assert client.get("/operations").status_code == 302
    assert client.get("/assets/operations.mjs").status_code == 302
    with client.session_transaction() as session:
        session["business_user"] = "approved-sub"
        session["business_until"] = 4_102_444_800
    before = dump(path)
    response = client.get("/api/operations")
    assert response.status_code == 200
    assert response.get_json()["read_only"] is True
    assert response.headers["Cache-Control"] == "no-store"
    assert client.get("/operations").status_code == 200
    assert client.get("/assets/operations.mjs").mimetype == "text/javascript"
    assert client.get("/api/operations?apply=true").status_code == 400
    for method in (client.post, client.put, client.delete):
        assert method("/api/operations", json={}).status_code in (403, 405)
    assert dump(path) == before


def test_preview_gate_and_disabled_adapter_and_error_redaction(operations, caplog):
    class Broken:
        def snapshot(self):
            raise RuntimeError("SECRET connection password")

    app = create_app(operations_browser=Broken())
    result = app.test_client().get("/api/operations")
    assert result.status_code == 503
    assert "SECRET" not in result.get_data(as_text=True) + caplog.text
    assert create_app().test_client().get("/api/operations").status_code == 503
    app = create_app(operations_browser=operations[1])
    protect_preview(app, "123456")
    client = app.test_client()
    assert client.get("/api/operations", base_url="https://localhost").status_code == 401
    with client.session_transaction(base_url="https://localhost") as session:
        import time
        session["authenticated_at"] = time.time()
    assert client.get("/api/operations", base_url="https://localhost").status_code == 200
