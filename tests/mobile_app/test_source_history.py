"""Synthetic isolated research history; no provider, bot or live DB access."""

from datetime import datetime, timezone
from decimal import Decimal
import json
import time
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select

from mobile_app.source_history import IsolatedSourceHistory, sanitize_result
from mobile_app.source_jobs import SourceScanJobs
from services.database_schema import CURRENT_SCHEMA_VERSION, ensure_database_schema
from services.database_tables import source_scan_history


@pytest.fixture
def history(tmp_path):
    path = tmp_path / "source-history.sqlite3"
    ensure_database_schema(path)
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    store = IsolatedSourceHistory(engine, scope="isolated_test", test_database_path=path)
    yield store
    engine.dispose()


def record(source="launch"):
    return {"id": uuid4().hex, "source": source, "category": None, "status": "running",
            "started_at": datetime.now(timezone.utc).isoformat(), "result": None, "message": None}


def completed(jobs, source, job_id):
    for _ in range(200):
        result = jobs.get(source, job_id)
        if result["status"] != "running":
            return result
        time.sleep(.005)
    raise AssertionError("Synthetic scan did not finish")


def test_close_waits_for_saved_scan_and_refuses_new_work(history):
    entered, release = Event(), Event()
    def blocked():
        entered.set()
        assert release.wait(5)
        return [{"name": "Synthetic shoe"}]
    jobs = SourceScanJobs(history=history, launch_runner=blocked)
    started = jobs.start("launch")
    assert entered.wait(2)
    try:
        with pytest.raises(RuntimeError, match="shutdown timeout"):
            jobs.close(timeout=0.01)
        assert history.get("launch", started["id"])["status"] == "unavailable"
        with pytest.raises(RuntimeError, match="stopping"):
            jobs.start("launch")
    finally:
        release.set()
        jobs.close(timeout=5)
    assert history.get("launch", started["id"])["status"] == "ready"


@pytest.mark.parametrize("source", ["launch", "brand_catalogue"])
def test_finished_results_survive_new_store_and_jobs_without_provider_rerun(history, source):
    calls = []
    rows = [{"name": "Synthetic shoe", "style_codes": ["TEST-001"], "listed_price_cad": Decimal("19.99")}]
    jobs = SourceScanJobs(history=history, launch_runner=lambda: calls.append(1) or rows,
                          brand_runner=lambda category: calls.append(category) or rows)
    try:
        started = jobs.start(source)
        saved = completed(jobs, source, started["id"])
        assert saved["status"] == "ready"
        recreated = IsolatedSourceHistory(history.engine, scope="isolated_test", test_database_path=history.engine.url.database)
        restarted = SourceScanJobs(history=recreated)
        try:
            restored = restarted.get(source, started["id"])
            assert restored["result"] == saved["result"]
            assert restored["result"]["items"][0]["listed_price_cad"] == "19.99"
            assert restored["result"]["items"][0]["checkout_price_cad"] is None
            assert restored["durable"] is True
            assert restored["finished_at"]
            assert restored["scope"] == "isolated_test"
            assert restarted.browse(source)["jobs"][0]["id"] == started["id"]
            assert "result" not in restarted.browse(source)["jobs"][0]
            assert len(calls) == 1
        finally:
            restarted.close()
    finally:
        jobs.close()


def test_saved_profitability_ranks_after_restart_with_exact_money(history):
    item = record()
    history.start(item)
    item.update(status="ready", result={"candidates": [
        {"name": "Test A", "product_id": "A", "checkout_price_cad": "0.10", "profit_cad": "0.03"},
        {"name": "Test B", "product_id": "B", "checkout_price_cad": "0.20", "profit_cad": "0.05"},
        {"name": "Missing cost", "product_id": "C", "checkout_price_cad": None, "profit_cad": "10.00"},
    ]})
    history.finish(item)
    jobs = SourceScanJobs(history=history,
                          launch_runner=lambda: {"source": "launch", "status": "unavailable"})
    try:
        from mobile_app.server import create_app

        later = jobs.start("launch")
        assert completed(jobs, "launch", later["id"])["status"] == "unavailable"
        latest = create_app(source_scans=jobs).test_client().get("/api/source-scans/launch/latest")
        assert latest.json["id"] == item["id"]
        ranked = jobs.rank_launch(item["id"], "0.30")
        assert ranked["total_checkout_price_cad"] == "0.30"
        assert ranked["total_profit_cad"] == "0.08"
        assert ranked["excluded_count"] == 1
    finally:
        jobs.close()


def test_failed_provider_exception_never_enters_history_or_client(history):
    def fail():
        raise RuntimeError("Bearer TOP-SECRET customer@example.com password=unsafe")
    jobs = SourceScanJobs(history=history, launch_runner=fail)
    try:
        item = jobs.start("launch")
        output = completed(jobs, "launch", item["id"])
        restored = history.get("launch", item["id"])
        assert output["status"] == restored["status"] == "unavailable"
        with history.engine.connect() as connection:
            raw = repr(connection.execute(select(source_scan_history)).all())
        assert "TOP-SECRET" not in raw + repr(output) + repr(restored)
        assert "customer@example.com" not in raw
    finally:
        jobs.close()


def test_allowlist_drops_unknown_fields_sensitive_text_and_url_credentials():
    result = sanitize_result({"items": [{
        "name": "Bearer PRIVATE", "style_codes": ["TEST-001", "customer@example.com"],
        "raw_error": "PRIVATE", "customer": {"email": "PRIVATE"}, "credentials": "PRIVATE",
        "url": "https://www.store.example.test/t/test?token=PRIVATE#PRIVATE",
        "image_url": "https://user:PRIVATE@static.store.example.test/a/image.jpg",
        "listed_price_cad": "N/A", "checkout_price_cad": 3.25,
        "profit_cad": "999.00", "seller_payout_cad": "999.00",
    }], "raw_provider": "PRIVATE", "profitability_available": False}, "launch")
    encoded = json.dumps(result)
    assert "PRIVATE" not in encoded and "@" not in encoded
    assert result["profitability_available"] is False
    item = result["items"][0]
    assert item["url"] == "https://www.store.example.test/t/test"
    assert item["image_url"] is None
    assert item["listed_price_cad"] is None and item["checkout_price_cad"] is None
    assert "profit_cad" not in item


def test_bound_does_not_silently_optimize_partial_profitable_rows():
    output = sanitize_result({"candidates": [
        {"product_id": str(index), "checkout_price_cad": "1.00", "profit_cad": "1.00"}
        for index in range(201)
    ]}, "launch")
    assert output["profitability_available"] is False
    assert output["truncated_count"] == 1
    assert len(output["items"]) == 200
    assert "candidates" not in output


def test_hard_capacity_preserves_existing_rows_and_prevents_runner(history, monkeypatch):
    monkeypatch.setattr("mobile_app.source_history.MAX_RECORDS", 1)
    first = record()
    history.start(first)
    calls = []
    jobs = SourceScanJobs(history=history, launch_runner=lambda: calls.append(1))
    try:
        with pytest.raises(ValueError, match="full"):
            jobs.start("launch")
        assert not calls
        assert history.get("launch", first["id"])["message"].startswith("This scan did not save")
        assert len(history.browse("launch")["jobs"]) == 1
    finally:
        jobs.close()


def test_history_uses_stable_ids_source_filter_and_bounded_cursor(history):
    ids = []
    for source in ("launch", "brand_catalogue", "launch", "launch"):
        item = record(source)
        ids.append(item["id"])
        history.start(item)
    page = history.browse("launch", limit=2)
    assert [row["id"] for row in page["jobs"]] == [ids[3], ids[2]]
    page2 = history.browse("launch", limit=2, after=page["next_after"])
    assert [row["id"] for row in page2["jobs"]] == [ids[0]]
    assert page2["next_after"] is None
    assert history.get("launch", ids[1]) is None
    for after in ("-1", "x", "0", "99999999999999999999", 1, True):
        with pytest.raises(ValueError):
            history.browse("launch", after=after)
    for limit in (0, 51, True, "2"):
        with pytest.raises(ValueError):
            history.browse("launch", limit=limit)


def test_finish_is_immutable_and_failed_retry_does_not_overwrite(history):
    item = record()
    history.start(item)
    item.update(status="ready", result={"items": [{"name": "Original"}]})
    history.finish(item)
    before = history.get("launch", item["id"])
    history.finish(item)
    assert history.get("launch", item["id"]) == before
    item.update(status="unavailable", result=None)
    with pytest.raises(ValueError, match="already saved"):
        history.finish(item)
    assert history.get("launch", item["id"])["result"]["items"][0]["name"] == "Original"


def test_configuration_rejects_implicit_wrong_memory_and_production_scope(history, tmp_path, monkeypatch):
    engine = history.engine
    for scope, path in (("production", engine.url.database), ("isolated_test", None), ("isolated_test", tmp_path / "wrong.db")):
        with pytest.raises(ValueError):
            IsolatedSourceHistory(engine, scope=scope, test_database_path=path)
    memory = create_engine("sqlite:///:memory:")
    try:
        with pytest.raises(ValueError):
            IsolatedSourceHistory(memory, scope="isolated_test", test_database_path=engine.url.database)
    finally:
        memory.dispose()
    monkeypatch.setattr("mobile_app.source_history.DEFAULT_SQLITE_PATH", __import__("pathlib").Path(engine.url.database))
    with pytest.raises(ValueError):
        IsolatedSourceHistory(engine, scope="isolated_test", test_database_path=engine.url.database)


def test_no_history_configuration_is_explicit_and_does_not_open_db():
    jobs = SourceScanJobs()
    try:
        assert jobs.browse("launch")["durable"] is False
        assert jobs.get("launch", "0" * 32) is None
    finally:
        jobs.close()


def test_history_route_auth_pagination_validation_and_no_business_writes(history):
    from mobile_app.business_auth import protect_business
    from mobile_app.server import create_app

    ids = []
    for _ in range(3):
        item = record()
        ids.append(item["id"])
        history.start(item)
    jobs = SourceScanJobs(history=history)
    app = create_app(source_scans=jobs, inventory_mode="business_readonly")
    protect_business(app, origin="https://inventory.example",
                     issuer="https://cognito-idp.ca-central-1.amazonaws.com/ca-central-1_Test",
                     client_id="ExampleClient123", allowed_emails=["owner@example.com"], session_key="x" * 64)
    client = app.test_client()
    try:
        assert client.get("/api/source-scans/launch").status_code == 401
        assert client.get(f"/api/source-scans/launch/{ids[0]}").status_code == 401
        with client.session_transaction() as session:
            session["business_user"] = "approved-sub"
            session["business_until"] = 4_102_444_800
        response = client.get("/api/source-scans/launch?limit=2")
        assert response.status_code == 200
        assert [item["id"] for item in response.json["jobs"]] == list(reversed(ids[1:]))
        assert client.get("/api/source-scans/launch?after=" + response.json["next_after"]).json["jobs"][0]["id"] == ids[0]
        assert client.get(f"/api/source-scans/launch/{ids[0]}").json["status"] == "unavailable"
        for query in ("limit=0", "limit=51", "limit=bad", "after=bad", "unexpected=1", "limit=1&limit=2"):
            assert client.get("/api/source-scans/launch?" + query).status_code == 400
        assert client.get("/api/source-scans/invalid").status_code == 404
        assert client.get(f"/api/source-scans/brand_catalogue/{ids[0]}").status_code == 404
        assert len(history.browse("launch")["jobs"]) == 3
    finally:
        jobs.close()


def test_history_disabled_route_and_safe_missing_schema_failure(tmp_path):
    from mobile_app.server import create_app

    assert create_app().test_client().get("/api/source-scans/launch").status_code == 503
    jobs = SourceScanJobs()
    try:
        response = create_app(source_scans=jobs).test_client().get("/api/source-scans/launch")
        assert response.status_code == 200 and response.json["durable"] is False
    finally:
        jobs.close()
    path = tmp_path / "empty.db"
    path.touch()
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    history = IsolatedSourceHistory(engine, scope="isolated_test", test_database_path=path)
    assert path.read_bytes() == b""
    calls = []
    jobs = SourceScanJobs(history=history, launch_runner=lambda: calls.append(1))
    try:
        client = create_app(source_scans=jobs).test_client()
        assert client.get("/api/source-scans/launch").status_code == 503
        response = client.post("/api/source-scans/launch", json={"category": None}, headers={"X-Scan-Request": "1"})
        assert response.status_code == 400
        assert "No scan was started" in response.json["error"]
        assert not calls
        assert "SQL" not in response.json["error"]
    finally:
        jobs.close()
        engine.dispose()


def test_latest_upgrade_preserves_every_existing_table_row(tmp_path, monkeypatch):
    from io import StringIO
    from pathlib import Path
    import sqlite3
    from alembic import command
    from alembic.config import Config

    path = tmp_path / "v13.db"
    config = Config(output_buffer=StringIO())
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "migrations"))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path.as_posix()}")
    command.upgrade(config, "g13a7c9e42b8")
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 13")
        connection.execute("""INSERT INTO activity_events
            (event_key,kind,status,severity,title,summary,occurred_at)
            VALUES ('test-preserved','source','succeeded','info','Synthetic','Existing test row','now')""")
        names = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        before = {name: connection.execute(f'SELECT * FROM "{name}"').fetchall() for name in names}
    ensure_database_schema(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert {name: connection.execute(f'SELECT * FROM "{name}"').fetchall() for name in names} == before
        assert connection.execute("SELECT COUNT(*) FROM source_scan_history").fetchone()[0] == 0
    ensure_database_schema(path)
    with sqlite3.connect(path) as connection:
        assert {name: connection.execute(f'SELECT * FROM "{name}"').fetchall() for name in names} == before


def test_source_history_postgres_migration_sql_is_additive(monkeypatch):
    from io import StringIO
    from pathlib import Path
    from alembic import command
    from alembic.config import Config

    output = StringIO()
    config = Config(output_buffer=output)
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "migrations"))
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://test:test@127.0.0.1/source_history_test")
    command.upgrade(config, "g13a7c9e42b8:h24b8d0f53c9", sql=True)
    sql = output.getvalue()
    assert "CREATE TABLE source_scan_history" in sql
    assert "SERIAL NOT NULL" in sql
    assert "DROP TABLE" not in sql and "DELETE FROM" not in sql
    assert "inventory_units" not in sql
