"""App repricer controls through HTTPS sessions, isolated SQLite and a fake Sheet."""

from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import time

import pytest
from sqlalchemy import update

from mobile_app.preview_auth import protect_preview
from mobile_app.production_job_runtime import next_repricer_at
from mobile_app.repricer_app_routes import AppRepricer
from mobile_app.server import create_app
from services.database_tables import inventory_units
from services.inventory_repository import InventoryRepository, InventoryUnitInput
from services.repricer_log import RepricerLog
from tests.services.test_repricer_live import LISTING_ID, LiveReader
from tests.services.test_repricer_run import FakeIdSheet


ORIGIN = "https://localhost"
HEADERS = {"Origin": ORIGIN, "X-Scan-Request": "1"}


def setup(tmp_path, monkeypatch, reader=None, scheduler_state=None):
    path = tmp_path / "synthetic-controls.sqlite3"
    repository, log = InventoryRepository(path), RepricerLog(path)
    unit, _ = repository.create_unit(InventoryUnitInput(
        location="TEST", purchase_date="11/14/2026", item_type="Footwear", style_code="ZZ0001-903",
        product_name="Synthetic pair", size="10", price_paid=Decimal("50"), total_cost=Decimal("50"),
        status="Inventory"))
    with repository.engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == unit.inventory_id)
                           .values(stockx_listing_id=LISTING_ID))
    reader = reader or LiveReader()
    sheet = FakeIdSheet(unit.inventory_id)

    def forbidden(*args, **kwargs):
        raise AssertionError("Implicit production service construction")

    from services import repricer_run
    monkeypatch.setattr(repricer_run, "StockxSellingReader", forbidden)
    monkeypatch.setattr(repricer_run, "get_inventory_sheet", forbidden)
    controller = AppRepricer(scope="isolated_test", reader=reader, repository=repository, sheet=sheet,
                             log=log, scheduler_state=scheduler_state, sleep=lambda _: None)
    app = create_app(repricer_app=controller)
    protect_preview(app, "123456")
    client = app.test_client()
    with client.session_transaction(base_url=ORIGIN) as state:
        state["authenticated_at"] = time.time()
    return client, controller, reader, repository, sheet


def state(client):
    response = client.get("/api/operations/repricer/controls", base_url=ORIGIN, headers=HEADERS)
    assert response.status_code == 200
    return response.get_json()


def post(client, csrf, path, body):
    return client.post(f"/api/operations/repricer/{path}", base_url=ORIGIN,
                       headers={**HEADERS, "X-CSRF-Token": csrf}, json=body)


def test_mode_and_pause_persist_with_confirmed_versions(tmp_path, monkeypatch):
    client, controller, *_ = setup(tmp_path, monkeypatch)
    current = state(client)
    assert (current["schedule_mode"], current["paused"], current["schedule_version"]) == ("ghost", False, 0)
    assert current["scheduler"]["running"] is False and current["scheduler"]["owner"] == "none"
    csrf = current["csrf_token"]
    change = {"request_id": "a" * 32, "control": "schedule_mode", "value": "active", "expected_version": 0}
    assert post(client, csrf, "controls", change).get_json()["version"] == 1
    assert post(client, csrf, "controls", {**change, "request_id": "b" * 32}).status_code == 409
    assert post(client, "wrong", "controls", {**change, "request_id": "c" * 32}).status_code == 403
    assert post(client, csrf, "controls", {**change, "value": "live", "request_id": "d" * 32,
                                           "expected_version": 1}).status_code == 400
    # A restarted server (new adapter) reads the same saved mode.
    restarted = AppRepricer(scope="isolated_test", reader=object(), repository=controller.repository,
                            sheet=object(), log=RepricerLog(controller.log.database_path))
    assert restarted.state()["schedule_mode"] == "active"


def test_manual_active_needs_review_then_confirmation_and_writes_only_the_ask(tmp_path, monkeypatch):
    client, controller, reader, repository, sheet = setup(tmp_path, monkeypatch)
    csrf = state(client)["csrf_token"]
    units, rows = deepcopy(repository.list_units()), deepcopy(sheet.rows)
    review = post(client, csrf, "active/review", {"request_id": "a" * 32}).get_json()
    assert [(d["current_ask"], d["proposed"]) for d in review["decreases"]] == [("150.00", "139.00")]
    assert reader.patches == []
    tampered = review["review_token"][:-2] + ("AA" if not review["review_token"].endswith("AA") else "BB")
    assert post(client, csrf, "active/confirm", {"request_id": "b" * 32, "review_token": tampered}).status_code == 409
    result = post(client, csrf, "active/confirm", {"request_id": "b" * 32,
                                                   "review_token": review["review_token"]}).get_json()
    assert result["counts"]["confirmed"] == 1 and reader.patches == [(LISTING_ID, Decimal("139"))]
    assert repository.list_units() == units and sheet.rows == rows


def test_pause_still_allows_review_but_blocks_confirmation(tmp_path, monkeypatch):
    client, *_, reader, _, _ = setup(tmp_path, monkeypatch)
    csrf = state(client)["csrf_token"]
    post(client, csrf, "controls", {"request_id": "c" * 32, "control": "pause", "value": "paused",
                                    "expected_version": 0})
    review = post(client, csrf, "active/review", {"request_id": "a" * 32}).get_json()
    assert review["active_blocked"] == "Active repricing is paused." and review["decreases"]
    result = post(client, csrf, "active/confirm", {"request_id": "b" * 32,
                                                   "review_token": review["review_token"]}).get_json()
    assert result["status"] == "skipped" and reader.patches == []


def test_incomplete_preview_does_not_look_like_a_successful_empty_check(tmp_path, monkeypatch):
    client, _, reader, _, sheet = setup(tmp_path, monkeypatch)
    def unavailable():
        raise OSError("fake Sheet unavailable")
    monkeypatch.setattr(sheet, "get_all_values", unavailable)
    review = post(client, state(client)["csrf_token"], "active/review", {"request_id": "a" * 32}).get_json()
    assert review["decreases"] == [] and review["review_token"] is None
    assert "finish checking prices" in review["preview_issue"]
    assert reader.patches == []


def test_uncertain_attempt_is_listed_and_rechecked_without_another_patch(tmp_path, monkeypatch):
    reader = LiveReader(failure=True)
    client, *_ = setup(tmp_path, monkeypatch, reader=reader)
    csrf = state(client)["csrf_token"]
    review = post(client, csrf, "active/review", {"request_id": "a" * 32}).get_json()
    result = post(client, csrf, "active/confirm", {"request_id": "b" * 32,
                                                   "review_token": review["review_token"]}).get_json()
    assert result["counts"]["unresolved"] == 1
    current = state(client)
    assert current["active_blocked"] and [a["live_status"] for a in current["attempts"]] == ["uncertain"]
    body = {"run_id": "b" * 32, "listing_id": LISTING_ID, "accept": False}
    assert post(client, csrf, "attempts/recheck", body).get_json()["observed"] == "new_ask_seen"
    assert post(client, csrf, "attempts/recheck", {**body, "accept": True}).status_code == 400
    assert post(client, csrf, "attempts/recheck", {**body, "accept": "old_ask_unchanged"}).get_json()["live_status"] == "uncertain"
    assert post(client, csrf, "attempts/recheck", {**body, "accept": "new_ask_seen"}).get_json()["live_status"] == "confirmed"
    assert state(client)["attempts"] == [] and len(reader.patches) == 1


def test_scheduler_state_comes_from_the_running_owner(tmp_path, monkeypatch):
    live = {"running": True, "owner": "postgres_lock", "detail": "InventoryIQ job owner is running.",
            "enabled_jobs": ["inventory_daily", "repricer_morning"], "next_repricer_at": "2026-11-17T14:00:00+00:00"}
    client, *_ = setup(tmp_path, monkeypatch, scheduler_state=lambda: live)
    scheduler = state(client)["scheduler"]
    assert scheduler["running"] is True and scheduler["repricer_jobs"] == ["repricer_morning"]
    assert next_repricer_at(datetime(2026, 11, 16, 15, tzinfo=timezone.utc)) == "2026-11-17T02:00:00+00:00"


def test_disabled_without_injection_and_scope_must_match(tmp_path, monkeypatch):
    app = create_app()
    protect_preview(app, "123456")
    client = app.test_client()
    with client.session_transaction(base_url=ORIGIN) as session_state:
        session_state["authenticated_at"] = time.time()
    assert client.get("/api/operations/repricer/controls", base_url=ORIGIN,
                      headers=HEADERS).get_json() == {"enabled": False}
    _, controller, *_ = setup(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        create_app(repricer_app=controller, inventory_mode="business_readonly")
