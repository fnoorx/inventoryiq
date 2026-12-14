"""Shared source history against a local PostgreSQL temporary table and fake scans."""

from datetime import datetime, timezone
from decimal import Decimal
import os
import time
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url, select
from sqlalchemy.pool import StaticPool

from mobile_app.source_history import PostgresSourceHistory
from mobile_app.source_activity import record_source_outcome
from mobile_app.source_jobs import SourceScanJobs
from services.database_tables import activity_events, source_scan_history


POSTGRES_URL = os.getenv("TEST_POSTGRES_DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(not POSTGRES_URL, reason="local TEST_POSTGRES_DATABASE_URL is not configured")
PRIVATE = "Bearer SECRET customer@example.com"


def local_url():
    parsed = make_url(POSTGRES_URL)
    if (parsed.get_backend_name() != "postgresql" or parsed.host != "127.0.0.1"
            or parsed.port != 5432 or parsed.username != "inventoryiq"
            or parsed.password != "local-development-only"
            or not (parsed.database or "").startswith("inventoryiq")):
        pytest.fail("Use a disposable local inventoryiq PostgreSQL database")
    return POSTGRES_URL


@pytest.fixture
def history():
    # StaticPool keeps the same local session so this temporary table shadows
    # any real history table. Closing it removes every synthetic row.
    engine = create_engine(local_url(), poolclass=StaticPool)
    with engine.begin() as connection:
        connection.exec_driver_sql("""CREATE TEMP TABLE source_scan_history (
            sequence BIGSERIAL PRIMARY KEY, id TEXT NOT NULL UNIQUE,
            source TEXT NOT NULL, category TEXT, status TEXT NOT NULL,
            started_at TEXT NOT NULL, finished_at TEXT, result_json TEXT
        ) ON COMMIT PRESERVE ROWS""")
    try:
        yield PostgresSourceHistory(engine, scope="shared_backend")
    finally:
        engine.dispose()


def record(source="launch"):
    return {"id": uuid4().hex, "source": source, "category": None, "status": "running",
            "started_at": datetime.now(timezone.utc).isoformat(), "result": None}


def test_shared_history_and_activity_commit_count_only_in_local_temporary_tables(history):
    with history.engine.begin() as connection:
        connection.exec_driver_sql("""CREATE TEMP TABLE activity_events (
            id BIGSERIAL PRIMARY KEY, event_key TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL, status TEXT NOT NULL, severity TEXT NOT NULL,
            title TEXT NOT NULL, summary TEXT NOT NULL, detail TEXT,
            action_url TEXT, occurred_at TEXT NOT NULL, read_at TEXT
        ) ON COMMIT PRESERVE ROWS""")
    saved = PostgresSourceHistory(history.engine, scope="shared_backend",
                                  activity_recorder=record_source_outcome)
    item = record("brand_catalogue")
    saved.start(item)
    item.update(status="ready", result={"source": "brand_catalogue", "items": [
        {"name": PRIVATE, "style_codes": ["TEST-001"], "listed_price_cad": "19.99"}
    ], "profitability_available": False})
    saved.finish(item)
    with history.engine.connect() as connection:
        event = connection.execute(select(activity_events)).mappings().one()
        row = connection.execute(select(source_scan_history)).mappings().one()
    assert row["status"] == "ready"
    assert event["event_key"] == f"source:{item['id']}"
    assert event["status"] == "completed"
    assert "1 saved products" in event["summary"]
    assert PRIVATE not in repr(event)


def completed(jobs, source, job_id):
    for _ in range(200):
        result = jobs.get(source, job_id)
        if result["status"] != "running":
            return result
        time.sleep(.005)
    raise AssertionError("Synthetic source scan did not finish")


@pytest.mark.parametrize("source", ["launch", "brand_catalogue"])
def test_fake_scans_survive_new_instance_with_exact_safe_shared_records(history, source):
    calls = []
    rows = [{"name": "Synthetic shoe", "style_codes": ["TEST-001"],
             "listed_price_cad": Decimal("19.99"), "provider_error": PRIVATE}]
    jobs = SourceScanJobs(history=history,
                          launch_runner=lambda: calls.append("launch") or rows,
                          brand_runner=lambda category: calls.append("brand") or rows)
    try:
        started = jobs.start(source)
        saved = completed(jobs, source, started["id"])
        assert saved["status"] == "ready" and saved["result"]["items"][0]["listed_price_cad"] == "19.99"
        restarted = SourceScanJobs(history=PostgresSourceHistory(history.engine, scope="shared_backend"))
        try:
            restored = restarted.get(source, started["id"])
            assert restored["scope"] == "shared_backend" and restored["durable"] is True
            assert restored["result"] == saved["result"]
            assert restarted.browse(source)["jobs"][0]["id"] == started["id"]
            assert len(calls) == 1
            with history.engine.connect() as connection:
                raw = repr(connection.execute(select(source_scan_history)).all())
            assert PRIVATE not in raw + repr(restored)
        finally:
            restarted.close()
    finally:
        jobs.close()


def test_atomic_capacity_refuses_new_scan_before_provider_call(history, monkeypatch):
    monkeypatch.setattr("mobile_app.source_history.MAX_RECORDS", 1)
    first = record()
    history.start(first)
    calls = []
    jobs = SourceScanJobs(history=history, launch_runner=lambda: calls.append(1))
    try:
        with pytest.raises(ValueError, match="full"):
            jobs.start("launch")
        assert calls == []
        assert history.get("launch", first["id"])["status"] == "unavailable"
        assert len(history.browse("launch")["jobs"]) == 1
    finally:
        jobs.close()


def test_completed_result_is_immutable_and_scope_is_explicit(history):
    first = record()
    history.start(first)
    first.update(status="ready", result={"items": [{"name": "Original"}]})
    history.finish(first)
    original = history.get("launch", first["id"])
    history.finish(first)
    first.update(status="unavailable", result=None)
    with pytest.raises(ValueError, match="already saved"):
        history.finish(first)
    assert history.get("launch", first["id"]) == original
    with pytest.raises(ValueError):
        PostgresSourceHistory(history.engine, scope="production")
