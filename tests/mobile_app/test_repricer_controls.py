"""Synthetic preview through HTTPS sessions, isolated SQLite and a fake Sheet."""

from copy import deepcopy
from decimal import Decimal
import sqlite3
import time

import pytest
from sqlalchemy import update

from mobile_app.preview_auth import protect_preview
from mobile_app.repricer_controls import IsolatedRepricerPreview
from mobile_app.server import create_app
from services.database_tables import inventory_units
from services.inventory_repository import InventoryRepository, InventoryUnitInput
from services.repricer_log import RepricerLog
from services.stockx_selling import StockxReadError
from tests.services.test_repricer_run import FakeReader, FakeIdSheet, payout
from tests.services.test_repricer_target import listing, market


ORIGIN = "https://localhost"
HEADERS = {"Origin": ORIGIN, "X-Scan-Request": "1"}


@pytest.fixture
def control(tmp_path, monkeypatch):
    path = tmp_path / "synthetic-preview.sqlite3"
    repository, log = InventoryRepository(path), RepricerLog(path)
    unit, _ = repository.create_unit(InventoryUnitInput(
        location="TEST", purchase_date="11/14/2026", item_type="Footwear", style_code="TEST-100",
        product_name="Synthetic pair", size="10", price_paid=Decimal("50"), total_cost=Decimal("50"),
        status="Inventory"))
    with repository.engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == unit.inventory_id)
                           .values(stockx_listing_id="A"))
    reader = FakeReader([listing("A", "150")], market(standard=("139", "140")),
                        payouts={"A": payout("127.50")})
    sheet = FakeIdSheet(unit.inventory_id)
    adapter = IsolatedRepricerPreview(scope="isolated_test", reader=reader,
                                     repository=repository, sheet=sheet, log=log)

    def forbidden(*args, **kwargs):
        raise AssertionError("Implicit production service construction or write")

    from services import repricer_run
    monkeypatch.setattr(repricer_run, "StockxSellingReader", forbidden)
    monkeypatch.setattr(repricer_run, "get_inventory_sheet", forbidden)
    monkeypatch.setattr(repricer_run, "run_repricer", forbidden)
    app = create_app(repricer_preview=adapter)
    protect_preview(app, "123456")
    client = app.test_client()
    with client.session_transaction(base_url=ORIGIN) as state:
        state["authenticated_at"] = time.time()
    yield app, client, adapter, path
    repository.engine.dispose()
    log.engine.dispose()


def table_snapshot(path):
    with sqlite3.connect(path) as connection:
        tables = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {name: connection.execute(f'SELECT * FROM "{name}"').fetchall() for (name,) in tables}


def token(client):
    response = client.get("/api/operations/repricer-preview/config", base_url=ORIGIN, headers=HEADERS)
    assert response.status_code == 200
    body = response.get_json()
    assert body["enabled"] is True and body["scope"] == "isolated_test" and body["mode"] == "shadow"
    return body["csrf_token"]


def post(client, csrf, **kwargs):
    return client.post("/api/operations/repricer-preview", base_url=ORIGIN,
                       headers={**HEADERS, "X-CSRF-Token": csrf}, **kwargs)


def test_real_preview_logic_only_adds_test_request_log_and_leaves_whole_inventory_and_sheet(control):
    app, client, adapter, path = control
    before, sheet_before = table_snapshot(path), deepcopy(adapter.sheet.rows)
    response = post(client, token(client), json={"scope": "isolated_test"})
    assert response.status_code == 200
    assert response.get_json() == {"scope": "isolated_test", "mode": "shadow", "prices_changed": False,
        "summary": {"decisions": 1, "would_lower": 1, "held": 0, "flagged": 0,
                    "market_errors": 0, "payout_errors": 0, "requests_made": 3}}
    after = table_snapshot(path)
    assert set(after) == set(before)
    assert {key: value for key, value in before.items() if key != "repricer_runs"} == {
        key: value for key, value in after.items() if key != "repricer_runs"}
    assert len(after["repricer_runs"]) == len(before["repricer_runs"]) + 1
    assert adapter.log.last_run().status == "preview"
    assert adapter.log.last_run().mode == "shadow"
    assert adapter.sheet.rows == sheet_before
    assert response.headers["Cache-Control"] == "no-store"


def test_sessions_origin_csrf_and_exact_scope_required_before_service_execution(control):
    app, client, adapter, path = control
    csrf = token(client)
    before = table_snapshot(path)
    for headers in ({**HEADERS}, {**HEADERS, "X-CSRF-Token": "wrong"},
                    {**HEADERS, "X-CSRF-Token": csrf, "Origin": "https://foreign.example"},
                    {"X-Scan-Request": "1", "X-CSRF-Token": csrf},
                    {**HEADERS, "X-CSRF-Token": csrf, "Sec-Fetch-Site": "cross-site"},
                    {"Origin": ORIGIN, "X-CSRF-Token": csrf}):
        assert client.post("/api/operations/repricer-preview", base_url=ORIGIN,
                           headers=headers, json={"scope": "isolated_test"}).status_code == 403
    other = app.test_client()
    assert other.get("/api/operations/repricer-preview/config", base_url=ORIGIN, headers=HEADERS).status_code == 401
    with other.session_transaction(base_url=ORIGIN) as state:
        state["authenticated_at"] = time.time()
    assert post(other, csrf, json={"scope": "isolated_test"}).status_code == 403
    for body in ({}, {"scope": "production"}, {"scope": "isolated_test", "live": True}, None, []):
        assert post(client, csrf, json=body).status_code == 400
    assert client.post("/api/operations/repricer-preview?live=true", base_url=ORIGIN,
        headers={**HEADERS, "X-CSRF-Token": csrf}, json={"scope": "isolated_test"}).status_code == 400
    assert table_snapshot(path) == before
    assert adapter.reader.requests_made == 0


def test_failures_and_provider_details_are_redacted_and_busy_does_not_retry(control, caplog):
    app, client, adapter, path = control
    csrf = token(client)
    adapter.reader.payouts["A"] = StockxReadError("SECRET provider body")
    response = post(client, csrf, json={"scope": "isolated_test"})
    assert response.status_code == 200 and response.get_json()["summary"]["payout_errors"] == 1
    assert "SECRET" not in response.get_data(as_text=True) + caplog.text
    adapter._lock.acquire()
    try:
        before = adapter.reader.requests_made
        assert post(client, csrf, json={"scope": "isolated_test"}).status_code == 409
        assert adapter.reader.requests_made == before
    finally:
        adapter._lock.release()
    adapter.reader.active_listings = lambda: (_ for _ in ()).throw(RuntimeError("SECRET token"))
    response = post(client, csrf, json={"scope": "isolated_test"})
    assert response.status_code == 503
    assert "SECRET" not in response.get_data(as_text=True) + caplog.text


def test_no_implicit_adapter_and_business_factory_cannot_enable_preview(control):
    app, client, adapter, path = control
    with pytest.raises(ValueError, match="disabled"):
        create_app(repricer_preview=adapter, inventory_mode="business_readonly")
    with pytest.raises(ValueError):
        IsolatedRepricerPreview(scope="production", reader=1, repository=1, sheet=1, log=1)
    with pytest.raises(ValueError):
        IsolatedRepricerPreview(scope="isolated_test", reader=None, repository=1, sheet=1, log=1)
    app = create_app()
    protect_preview(app, "123456")
    client = app.test_client()
    with client.session_transaction(base_url=ORIGIN) as state:
        state["authenticated_at"] = time.time()
    response = client.get("/api/operations/repricer-preview/config", base_url=ORIGIN, headers=HEADERS)
    assert response.get_json() == {"enabled": False}
    assert post(client, "irrelevant", json={"scope": "isolated_test"}).status_code in (403, 503)
    assert client.get("/api/operations/repricer/status", base_url=ORIGIN, headers=HEADERS).status_code == 503
    assert client.get("/api/operations/repricer/report/" + "a" * 32, base_url=ORIGIN, headers=HEADERS).status_code == 503


def control_post(client, csrf, action, body=None):
    return client.post(f"/api/operations/repricer/{action}", base_url=ORIGIN,
        headers={**HEADERS, "X-CSRF-Token": csrf},
        json=body if body is not None else {"scope": "isolated_test"})


def test_test_controls_require_separate_opt_in_and_business_remains_disabled(control):
    app, client, adapter, path = control
    csrf = token(client)
    before = table_snapshot(path)
    assert control_post(client, csrf, "start").status_code == 503
    assert control_post(client, csrf, "run", {"scope": "isolated_test", "request_id": "a" * 32}).status_code == 503
    assert table_snapshot(path) == before
    adapter.allow_test_controls = True
    with pytest.raises(ValueError, match="disabled"):
        create_app(repricer_preview=adapter, inventory_mode="business_readonly")


def test_test_decision_run_saves_exact_decisions_without_any_inventory_sheet_or_live_change(control):
    app, client, adapter, path = control
    adapter.allow_test_controls = True
    before, sheet_before = table_snapshot(path), deepcopy(adapter.sheet.rows)
    csrf = token(client)
    body = {"scope": "isolated_test", "request_id": "a" * 32}
    response = control_post(client, csrf, "run", body)
    assert response.status_code == 200
    result = response.get_json()
    assert result["run"]["status"] == "completed" and result["run"]["mode"] == "shadow"
    assert result["run"]["requests_made"] == 3 and result["total_decisions"] == 1
    decision, = result["decisions"]
    assert decision["listing_id"] == "A" and decision["inventory_id"] == "INV-000001"
    assert decision["current_ask"] == "150.00" and decision["proposed"] == "139.00"
    assert decision["total_cost"] == "50.00" and decision["floor"] == "50.00"
    assert decision["payout_check"] == "match" and decision["stockx_payout"] == "127.50"
    assert decision["live_status"] is None and decision["live_operation_id"] is None
    after = table_snapshot(path)
    changed = {name for name in before if before[name] != after[name]}
    assert changed == {"repricer_runs", "repricer_decisions"}
    assert adapter.sheet.rows == sheet_before
    # An uncertain response retry returns its original durable result with no reads/writes.
    assert control_post(client, csrf, "run", body).get_json() == result
    assert table_snapshot(path) == after and adapter.reader.requests_made == 3
    response = control_post(client, csrf, "run", {**body, "request_id": "b" * 32})
    assert response.get_json()["run"]["requests_made"] == 3
    assert adapter.reader.requests_made == 6


def test_switch_is_test_only_idempotent_and_stopped_run_logs_without_reads(control):
    app, client, adapter, path = control
    adapter.allow_test_controls = True
    csrf = token(client)
    before = table_snapshot(path)
    response = control_post(client, csrf, "stop")
    assert response.get_json() == {"scope": "isolated_test", "enabled": False, "scheduler_running": False}
    stopped = table_snapshot(path)
    assert {key for key in before if before[key] != stopped[key]} == {"repricer_state"}
    assert control_post(client, csrf, "stop").status_code == 200
    assert table_snapshot(path) == stopped
    result = control_post(client, csrf, "run", {"scope": "isolated_test", "request_id": "c" * 32}).get_json()
    assert result["run"]["status"] == "skipped" and result["total_decisions"] == 0
    assert adapter.reader.requests_made == 0
    assert control_post(client, csrf, "start").get_json()["enabled"] is True
    assert adapter.log.switch().enabled is True


def test_status_and_paged_report_read_only_redact_provider_text_and_preserve_missing_money(control):
    from services.repricer_log import RunRecord
    app, client, adapter, path = control
    records = [{"listing_id": f"TEST-{number}", "inventory_id": "INV-000001", "action": "hold",
                "reason": "SECRET provider reason", "detail": "SECRET provider detail", "current_ask": None,
                "total_cost": Decimal("50.01"), "live_note": "SECRET live note", "fee_settings": "SECRET fees",
                "product_name": "SECRET private text", "live_operation_id": "operation-123"} for number in range(101)]
    adapter.log.save_run(RunRecord("d" * 32, "manual", "2026-11-15", "2026-11-15T13:00:00+00:00",
        "2026-11-15T13:01:00+00:00", "completed", 2, "SECRET run note"), records)
    before = table_snapshot(path)
    status = client.get("/api/operations/repricer/status", base_url=ORIGIN, headers=HEADERS)
    assert status.status_code == 200
    assert status.get_json()["scheduler_running"] is False and status.get_json()["read_only"] is True
    response = client.get("/api/operations/repricer/report/" + "d" * 32, base_url=ORIGIN, headers=HEADERS)
    report = response.get_json()
    assert report["total_decisions"] == 101 and len(report["decisions"]) == 100
    assert "SECRET" not in response.get_data(as_text=True) + status.get_data(as_text=True)
    decision = report["decisions"][0]
    assert decision["current_ask"] is None and decision["total_cost"] == "50.01" and decision["reason"] is None
    assert decision["live_operation_id"] == "operation-123"
    last = client.get("/api/operations/repricer/report/" + "d" * 32 + "?after=" + report["next_after"],
                      base_url=ORIGIN, headers=HEADERS).get_json()
    assert len(last["decisions"]) == 1 and last["next_after"] is None
    assert last["decisions"][0]["decision_id"] not in {row["decision_id"] for row in report["decisions"]}
    assert table_snapshot(path) == before and adapter.reader.requests_made == 0


def test_new_routes_reject_invalid_requests_before_reading_or_writing(control):
    app, client, adapter, path = control
    adapter.allow_test_controls = True
    csrf = token(client)
    before = table_snapshot(path)
    for action in ("start", "stop", "run"):
        assert control_post(client, "wrong", action).status_code == 403
    for body in ({"scope": "production"}, {"scope": "isolated_test", "live": True},
                 {"scope": "isolated_test", "request_id": "wrong"}, {"scope": "isolated_test"}):
        assert control_post(client, csrf, "run", body).status_code == 400
    for suffix in ("invalid", "a" * 32 + "?live=1", "a" * 32 + "?after=invalid",
                   "a" * 32 + "?after=" + "a" * 32 + "&after=" + "b" * 32):
        assert client.get("/api/operations/repricer/report/" + suffix, base_url=ORIGIN, headers=HEADERS).status_code == 400
    assert client.get("/api/operations/repricer/report/" + "f" * 32, base_url=ORIGIN, headers=HEADERS).status_code == 404
    unsigned = app.test_client()
    assert unsigned.get("/api/operations/repricer/status", base_url=ORIGIN, headers=HEADERS).status_code == 401
    assert unsigned.get("/api/operations/repricer/report/" + "a" * 32, base_url=ORIGIN, headers=HEADERS).status_code == 401
    assert table_snapshot(path) == before and adapter.reader.requests_made == 0


def test_test_decision_read_failure_and_budget_are_durable_without_raw_errors(control, caplog):
    from datetime import datetime, timezone
    from services.repricer_log import RunRecord
    from services.repricer_run import DAILY_REQUEST_CAP
    app, client, adapter, path = control
    adapter.allow_test_controls = True
    csrf = token(client)
    def broken():
        adapter.reader._count()
        raise RuntimeError("SECRET credentials")
    adapter.reader.active_listings = broken
    response = control_post(client, csrf, "run", {"scope": "isolated_test", "request_id": "e" * 32})
    assert response.get_json()["run"]["status"] == "failed"
    assert response.get_json()["run"]["requests_made"] == 1
    assert "SECRET" not in response.get_data(as_text=True) + caplog.text + str(table_snapshot(path))
    day = datetime.now(timezone.utc).date().isoformat()
    adapter.log.save_run(RunRecord("f" * 32, "manual", day, day + "T01:00:00+00:00", None,
                                   "completed", DAILY_REQUEST_CAP, None))
    result = control_post(client, csrf, "run", {"scope": "isolated_test", "request_id": "1" * 32}).get_json()
    assert result["run"]["status"] == "skipped" and result["run"]["requests_made"] == 0
    assert adapter.reader.requests_made == 1


def test_test_request_budget_exhaustion_and_busy_controls_do_not_write_partial_decisions(control, monkeypatch):
    from services import repricer_run
    app, client, adapter, path = control
    adapter.allow_test_controls = True
    csrf = token(client)
    adapter._lock.acquire()
    before = table_snapshot(path)
    try:
        assert control_post(client, csrf, "stop").status_code == 409
        assert control_post(client, csrf, "run", {"scope": "isolated_test", "request_id": "2" * 32}).status_code == 409
        assert table_snapshot(path) == before and adapter.reader.requests_made == 0
    finally:
        adapter._lock.release()
    monkeypatch.setattr(repricer_run, "REPRICER_REQUEST_BUDGET", 2)
    result = control_post(client, csrf, "run", {"scope": "isolated_test", "request_id": "2" * 32}).get_json()
    assert result["run"]["status"] == "failed" and result["total_decisions"] == 0
    assert result["run"]["requests_made"] == 2 and adapter.reader.requests_made == 2


def test_repricer_page_and_module_require_preview_sign_in(control):
    app, client, adapter, path = control
    for route, text in (("/repricer", "Repricer history"), ("/assets/repricer.mjs", "bootRepricer")):
        response = client.get(route, base_url=ORIGIN)
        assert response.status_code == 200 and text in response.get_data(as_text=True)
        assert response.headers["Cache-Control"] == "no-store"
        assert app.test_client().get(route, base_url=ORIGIN).status_code in (302, 401)


def test_report_money_uses_explicit_half_up_and_preserves_unknown_values():
    from mobile_app.repricer_controls import _amount, _run
    assert _amount(Decimal("50.005")) == "50.01"
    assert _amount(Decimal("50.004")) == "50.00"
    assert _amount(Decimal("-50.005")) == "-50.01"
    for value in (None, "N/A", "NaN", "Infinity", "10000000000"):
        assert _amount(value) is None
    result = _run({"run_id": None, "started_at": None, "finished_at": None, "status": None,
                   "mode": None, "requests_made": None})
    assert result["run_id"] is None and result["status"] == "unknown"


def test_ghost_control_works_stopped_and_is_idempotent(control):
    app, client, adapter, path = control
    adapter.allow_test_controls = True
    adapter.log.set_enabled(False, "test")
    before, sheet_before = table_snapshot(path), deepcopy(adapter.sheet.rows)
    csrf = token(client)
    payload = {"scope": "isolated_test", "request_id": "a" * 32}
    response = client.post("/api/operations/repricer/ghost", base_url=ORIGIN,
                           headers={**HEADERS, "X-CSRF-Token": csrf}, json=payload)
    assert response.status_code == 200
    assert response.get_json()["run"]["status"] == "completed"
    assert len(response.get_json()["decisions"]) == 1
    after = table_snapshot(path)
    assert {key for key in before if before[key] != after[key]} == {"repricer_runs", "repricer_decisions"}
    assert adapter.sheet.rows == sheet_before
    reads = adapter.reader.requests_made
    retry = client.post("/api/operations/repricer/ghost", base_url=ORIGIN,
                        headers={**HEADERS, "X-CSRF-Token": csrf}, json=payload)
    assert retry.get_json() == response.get_json() and adapter.reader.requests_made == reads
    bad = client.post("/api/operations/repricer/ghost", base_url=ORIGIN,
                      headers={**HEADERS, "X-CSRF-Token": csrf}, json={**payload, "extra": True})
    assert bad.status_code == 400
