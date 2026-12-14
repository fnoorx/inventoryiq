from decimal import Decimal
import json
import time
from uuid import uuid4

from flask import Flask
import pytest
from sqlalchemy import select, update

from mobile_app.direct_sales import CopiedSalesSheet
from mobile_app.listing_links import CopiedListing, IsolatedListingLinks
from mobile_app.listing_link_routes import register_listing_links
from services.database_tables import activity_events, inventory_units
from services.inventory_repository import InventoryRepository, InventoryUnitInput


ID, OTHER = "INV-000001", "INV-000002"


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "listing-links.sqlite3"
    repo = InventoryRepository(path)
    for _ in range(2):
        repo.create_unit(InventoryUnitInput(location="Test", purchase_date="11/01/2026",
            item_type="Footwear", product_name="Synthetic", style_code="TEST-01", size="9",
            price_paid=Decimal("10"), total_cost=Decimal("11.30")))
    with repo.engine.begin() as connection:
        connection.execute(update(inventory_units).values(sheet_sync_status="synced", status="Inventory"))
    sheet = CopiedSalesSheet([["Inventory ID", "Style Code", "Size", "Status", "StockX Listing ID"],
        [ID, "TEST-01", "9", "Inventory", ""], [OTHER, "TEST-01", "9", "Inventory", ""]])
    controller = IsolatedListingLinks(engine=repo.engine, scope="isolated_test", test_database_path=path,
        sheet=sheet, listings=(CopiedListing("listing-1", "TEST01", "9", "FLEX"),))
    yield repo, sheet, controller
    repo.engine.dispose()


def confirm(controller, review, request_id=None):
    return controller.confirm(owner="tester", inventory_id=ID, listing_id="listing-1",
        request_id=request_id or uuid4().hex, review_token=review["review_token"])


def test_review_confirm_full_snapshots_undo_and_restart_retry(setup):
    repo, sheet, controller = setup
    original = sheet.get_all_values()
    review = controller.review(owner="tester", inventory_id=ID, listing_id="listing-1")
    assert sheet.get_all_values() == original
    request_id = uuid4().hex
    assert confirm(controller, review, request_id)["status"] == "succeeded"
    assert repo.get(ID).stockx_listing_id == "listing-1"
    assert repo.get(ID).status == "Consigned" and repo.get(ID).sheet_sync_status == "synced"
    assert sheet.get_all_values()[2] == original[2]
    before = json.loads((controller.snapshots / f"{request_id}-before.json").read_text())
    assert before["sheet"] == original and len(before["inventory"]) == 2
    assert (controller.snapshots / f"{request_id}-after.json").is_file()
    controller._signer = None  # durable UUID result precedes ephemeral review validation
    assert confirm(controller, review, request_id)["status"] == "succeeded"
    with repo.engine.connect() as connection:
        events = connection.execute(select(activity_events)).mappings().all()
    assert len(events) == 1 and json.loads(events[0]["detail"])["undo"][0]["old_value"] is None


def test_stale_db_sheet_or_forged_review_never_write(setup):
    repo, sheet, controller = setup
    review = controller.review(owner="tester", inventory_id=ID, listing_id="listing-1")
    with repo.engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == OTHER).values(location="Changed"))
    with pytest.raises(ValueError, match="changed"):
        confirm(controller, review)
    review = controller.review(owner="tester", inventory_id=ID, listing_id="listing-1")
    sheet._rows[2][1] = "CHANGED"
    with pytest.raises(ValueError, match="changed"):
        confirm(controller, review)
    with pytest.raises(ValueError, match="again"):
        confirm(controller, {"review_token": "forged"})
    assert repo.get(ID).stockx_listing_id is None


def test_move_link_is_reviewed_and_changes_only_two_ids(setup):
    repo, sheet, controller = setup
    with repo.engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == OTHER).values(stockx_listing_id="listing-1"))
    sheet._rows[2][4] = "listing-1"
    review = controller.review(owner="tester", inventory_id=ID, listing_id="listing-1")
    assert {change["inventory_id"] for change in review["changes"]} == {ID, OTHER}
    assert confirm(controller, review)["status"] == "succeeded"
    assert repo.get(OTHER).stockx_listing_id is None and repo.get(OTHER).status == "Inventory"


def test_uncertain_sheet_reply_never_replays_and_keeps_db_pending(setup, monkeypatch):
    repo, sheet, controller = setup
    real = sheet.batch_update
    calls = []
    def ambiguous(*args, **kwargs):
        calls.append(1)
        real(*args, **kwargs)
        raise RuntimeError("Bearer private provider failure")
    monkeypatch.setattr(sheet, "batch_update", ambiguous)
    review = controller.review(owner="tester", inventory_id=ID, listing_id="listing-1")
    request_id = uuid4().hex
    assert confirm(controller, review, request_id)["status"] == "needs_review"
    assert confirm(controller, review, request_id)["status"] == "needs_review" and calls == [1]
    assert repo.get(ID).sheet_pending_fields and repo.get(ID).sheet_sync_status == "retry_pending"
    with repo.engine.connect() as connection:
        assert "Bearer" not in repr(connection.execute(select(activity_events)).all())


def test_whole_tab_corruption_is_not_success(setup, monkeypatch):
    repo, sheet, controller = setup
    real = sheet.batch_update
    def corrupt(*args, **kwargs):
        real(*args, **kwargs)
        sheet._rows[2][1] = "unexpected"
    monkeypatch.setattr(sheet, "batch_update", corrupt)
    review = controller.review(owner="tester", inventory_id=ID, listing_id="listing-1")
    assert confirm(controller, review)["status"] == "needs_review"
    assert repo.get(ID).sheet_sync_status == "retry_pending"


def test_routes_auth_origin_csrf_default_off_and_business_guard(setup):
    _, _, controller = setup
    app = Flask(__name__)
    app.secret_key = "test-only-secret"
    register_listing_links(app, controller=controller)
    client = app.test_client()
    url = "https://localhost"
    headers = {"X-Scan-Request": "1", "Origin": url}
    route = "/api/operations/listing-links/"
    assert client.get(route + "config", base_url=url, headers=headers).status_code == 401
    with client.session_transaction(base_url=url) as state:
        state["authenticated_at"] = time.time()
    config = client.get(route + "config", base_url=url, headers=headers).get_json()
    payload = {"scope": "isolated_test", "inventory_id": ID, "listing_id": "listing-1"}
    assert client.post(route + "review", base_url=url, headers=headers, json=payload).status_code == 403
    headers["X-CSRF-Token"] = config["csrf_token"]
    assert client.post(route + "review", base_url=url, headers={**headers, "Origin": "https://evil.invalid"}, json=payload).status_code == 403
    review = client.post(route + "review", base_url=url, headers=headers, json=payload).get_json()
    response = client.post(route + "confirm", base_url=url, headers=headers,
        json={**payload, "request_id": uuid4().hex, "review_token": review["review_token"]})
    assert response.get_json()["status"] == "succeeded"
    with pytest.raises(ValueError, match="isolated"):
        register_listing_links(Flask("business"), controller=controller, inventory_mode="business_readonly")
    disabled = Flask("disabled")
    disabled.secret_key = "test-only"
    register_listing_links(disabled)
    client = disabled.test_client()
    with client.session_transaction(base_url=url) as state:
        state["authenticated_at"] = time.time()
    assert client.get(route + "config", base_url=url, headers={"X-Scan-Request": "1"}).get_json() == {"enabled": False}
