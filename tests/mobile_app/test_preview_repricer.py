"""The phone preview shows repricer controls backed only by synthetic fakes."""

import time

import pytest

from mobile_app import preview_repricer
from mobile_app.preview_auth import protect_preview
from mobile_app.preview_repricer import FakePreviewSelling, preview_app_repricer
from mobile_app.server import create_app
from services import repricer_run

ORIGIN = "https://localhost"
HEADERS = {"Origin": ORIGIN, "X-Scan-Request": "1"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("The preview must never build a real StockX reader or Sheet")

    monkeypatch.setattr(repricer_run, "StockxSellingReader", forbidden)
    monkeypatch.setattr(repricer_run, "get_inventory_sheet", forbidden)
    controller = preview_app_repricer(tmp_path / "preview.sqlite3")
    app = create_app(repricer_app=controller)
    protect_preview(app, "123456")
    test_client = app.test_client()
    with test_client.session_transaction(base_url=ORIGIN) as state:
        state["authenticated_at"] = time.time()
    test_client.controller = controller
    return test_client


def post(client, csrf, path, body):
    return client.post(f"/api/operations/repricer/{path}", base_url=ORIGIN,
                       headers={**HEADERS, "X-CSRF-Token": csrf}, json=body)


def test_preview_exposes_isolated_controls_with_ghost_default_and_mode_change(client):
    state = client.get("/api/operations/repricer/controls", base_url=ORIGIN, headers=HEADERS).get_json()
    assert state["enabled"] is True and state["scope"] == "isolated_test"
    assert (state["schedule_mode"], state["paused"]) == ("ghost", False)
    saved = post(client, state["csrf_token"], "controls", {
        "request_id": "a" * 32, "control": "schedule_mode", "value": "off", "expected_version": 0})
    assert saved.get_json()["version"] == 1


def test_review_and_confirm_use_only_the_fake_reader(client):
    csrf = client.get("/api/operations/repricer/controls", base_url=ORIGIN,
                      headers=HEADERS).get_json()["csrf_token"]
    reader = client.controller._reader_source()
    assert isinstance(reader, FakePreviewSelling)
    review = post(client, csrf, "active/review", {"request_id": "b" * 32}).get_json()
    lowered = {item["inventory_id"]: (item["current_ask"], item["proposed"]) for item in review["decreases"]}
    assert lowered == {"INV-9000001": ("150.00", "139.00"), "INV-9000002": ("210.00", "199.00"),
                       "INV-9000003": ("160.00", "149.00")}
    assert reader.patches == [] and review["review_token"]
    done = post(client, csrf, "active/confirm", {
        "request_id": "c" * 32, "review_token": review["review_token"]}).get_json()
    assert done["status"] == "completed" and done["counts"]["confirmed"] == 3
    assert len(reader.patches) == 3 and client.controller.attempts() == []
    # Fake listings now sit at the lowest ask, so a second review proposes nothing.
    again = post(client, csrf, "active/review", {"request_id": "d" * 32}).get_json()
    assert again["decreases"] == [] and again["review_token"] is None


def test_synthetic_units_are_in_memory_and_clearly_labelled():
    units = preview_repricer.synthetic_units()
    assert all(unit.inventory_id.startswith("INV-900") and unit.location == "SYN" for unit in units)
