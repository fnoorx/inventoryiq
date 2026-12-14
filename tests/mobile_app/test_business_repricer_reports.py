"""Authenticated saved repricer reads against the deployed f74 table layout."""

import sqlite3
import time
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, insert

from mobile_app.business_auth import protect_business
from mobile_app.repricer_reports import BusinessRepricerReports
from mobile_app.server import create_app
from services.database_tables import metadata, repricer_decisions, repricer_runs, repricer_state


ORIGIN = "https://inventory.example"
HEADERS = {"Origin": ORIGIN, "X-Scan-Request": "1"}
RUN = "a" * 32
PRIVATE = "SECRET customer@example.com https://provider.invalid/signed"


@pytest.fixture
def saved_ledger(tmp_path):
    path = tmp_path / "synthetic-f74-repricer.sqlite3"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    metadata.create_all(engine, tables=[repricer_state, repricer_runs, repricer_decisions])
    with engine.begin() as connection:
        connection.execute(insert(repricer_state).values(
            name="repricer", enabled=True, changed_by=PRIVATE,
            changed_at="2026-11-14T12:00:00+00:00"))
        connection.execute(insert(repricer_runs).values(
            run_id=RUN, trigger="schedule", utc_day="2026-11-14",
            started_at="2026-11-14T14:00:00+00:00", finished_at="2026-11-14T14:03:00+00:00",
            status="completed", mode="live", requests_made=5, note=PRIVATE))
        connection.execute(insert(repricer_decisions), [dict(
            decision_id=f"{number:032x}", run_id=RUN, listing_id=f"LISTING-{number}",
            inventory_id="INV-000001", current_ask=Decimal("100.00"),
            proposed=Decimal("99.01"), action="would_lower", flagged=False,
            live_status="confirmed", live_operation_id=f"operation-{number}", live_note=PRIVATE,
        ) for number in range(1, 102)])
    app = create_app(inventory_mode="business_readonly", repricer_reports=BusinessRepricerReports(engine))
    protect_business(app, origin=ORIGIN,
        issuer="https://cognito-idp.ca-central-1.amazonaws.com/ca-central-1_Test",
        client_id="ExampleClient123", allowed_emails=["owner@example.com"], session_key="x" * 64)
    try:
        yield app, path
    finally:
        engine.dispose()


def signed_in(app):
    client = app.test_client()
    with client.session_transaction() as state:
        state["business_user"] = "approved-sub"
        state["business_until"] = time.time() + 60
    return client


def snapshot(path):
    with sqlite3.connect(path) as connection:
        return {name: connection.execute(f'SELECT * FROM "{name}"').fetchall()
                for (name,) in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")}


def test_saved_live_status_and_paginated_decisions_are_read_only_and_redacted(saved_ledger):
    app, path = saved_ledger
    client = signed_in(app)
    before = snapshot(path)
    config = client.get("/api/operations/repricer-preview/config", headers=HEADERS).get_json()
    assert config == {"enabled": True, "scope": "business_readonly", "mode": "saved_reports",
                      "controls_enabled": False}
    response = client.get("/api/operations/repricer/status", headers=HEADERS)
    assert response.status_code == 200
    status = response.get_json()
    assert status["scope"] == "business_readonly" and status["read_only"] is True
    assert status["enabled"] is True and status["scheduler_running"] is None
    assert status["runs"][0]["mode"] == "live" and status["runs"][0]["run_id"] == RUN
    first = client.get(f"/api/operations/repricer/report/{RUN}", headers=HEADERS)
    assert first.status_code == 200
    report = first.get_json()
    assert report["total_decisions"] == 101 and len(report["decisions"]) == 100
    assert report["live_summary"] == {
        "suggested_decreases": 101, "confirmed": 101, "held": 0, "failed": 0,
        "prepared": 0, "submitted": 0, "uncertain": 0, "not_attempted": 0,
        "unknown": 0, "needs_review": False,
    }
    assert report["decisions"][0]["current_ask"] == "100.00"
    assert report["decisions"][0]["live_status"] == "confirmed"
    second = client.get(f"/api/operations/repricer/report/{RUN}?after={report['next_after']}", headers=HEADERS)
    assert len(second.get_json()["decisions"]) == 1 and second.get_json()["next_after"] is None
    assert PRIVATE not in response.get_data(as_text=True) + first.get_data(as_text=True) + second.get_data(as_text=True)
    assert snapshot(path) == before


def test_live_summary_counts_all_pages_and_unattempted_decisions(saved_ledger):
    app, path = saved_ledger
    with sqlite3.connect(path) as connection:
        for number, status in enumerate(("held", "failed", "prepared", "submitted", "uncertain", None, "other"), 1):
            connection.execute("UPDATE repricer_decisions SET live_status=? WHERE decision_id=?",
                               (status, f"{number:032x}"))
    before = snapshot(path)
    reply = signed_in(app).get(f"/api/operations/repricer/report/{RUN}?after={'9' * 32}", headers=HEADERS)
    assert reply.status_code == 200
    summary = reply.get_json()["live_summary"]
    assert summary == {
        "suggested_decreases": 101, "confirmed": 94, "held": 1, "failed": 1,
        "prepared": 1, "submitted": 1, "uncertain": 1, "not_attempted": 1,
        "unknown": 1, "needs_review": True,
    }
    assert snapshot(path) == before


def test_business_reports_require_login_and_cannot_enable_test_or_live_controls(saved_ledger):
    app, path = saved_ledger
    client = signed_in(app)
    before = snapshot(path)
    assert app.test_client().get("/api/operations/repricer/status", headers=HEADERS).status_code == 401
    assert app.test_client().get(f"/api/operations/repricer/report/{RUN}", headers=HEADERS).status_code == 401
    assert client.get("/api/operations/repricer/status?live=1", headers=HEADERS).status_code == 400
    assert client.get(f"/api/operations/repricer/report/{RUN}?after=bad", headers=HEADERS).status_code == 400
    for action in ("run", "start", "stop"):
        reply = client.post(f"/api/operations/repricer/{action}", headers=HEADERS,
                            json={"scope": "isolated_test", "request_id": "b" * 32})
        assert reply.status_code == 503
    assert client.post("/api/operations/repricer-preview", headers=HEADERS,
                       json={"scope": "isolated_test"}).status_code in (403, 503)
    assert snapshot(path) == before


def test_business_reader_is_explicit_and_missing_ledger_fails_closed(tmp_path):
    path = tmp_path / "no-repricer.sqlite3"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        with pytest.raises(ValueError):
            create_app(repricer_reports=BusinessRepricerReports(engine))
        app = create_app(inventory_mode="business_readonly", repricer_reports=BusinessRepricerReports(engine))
        protect_business(app, origin=ORIGIN,
            issuer="https://cognito-idp.ca-central-1.amazonaws.com/ca-central-1_Test",
            client_id="ExampleClient123", allowed_emails=["owner@example.com"], session_key="x" * 64)
        response = signed_in(app).get("/api/operations/repricer/status", headers=HEADERS)
        assert response.status_code == 503 and "password" not in response.get_data(as_text=True)
    finally:
        engine.dispose()
