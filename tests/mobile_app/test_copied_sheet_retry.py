from decimal import Decimal
import json
import time
from uuid import uuid4

import pytest
from sqlalchemy import update

from mobile_app.copied_sheet_retry import CopiedSheetRetry
from mobile_app.direct_sales import CopiedSalesSheet
from mobile_app.isolated_sheet_retry import IsolatedSheetRetry
from services.database_tables import inventory_units
from services.inventory_repository import InventoryRepository, InventoryUnitInput


ID = "INV-000001"
HEADERS = ["Inventory ID", "Location", "Purchase Date", "Status", "Item Type", "Style Code",
           "Product Name", "Size", "Price Paid", "Total Cost", "Receipt Reference", "StockX Listing ID"]


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "copied-retry.sqlite3"
    repo = InventoryRepository(path)
    repo.create_unit(InventoryUnitInput(location="Test", purchase_date="11/01/2026",
        item_type="Footwear", product_name="Synthetic", style_code="TEST-01", size="9",
        price_paid=Decimal("10"), total_cost=Decimal("11.30"), receipt_reference="receipt-test"))
    sheet = CopiedSalesSheet([HEADERS[:]])
    adapter = CopiedSheetRetry(engine=repo.engine, scope="isolated_test", test_database_path=path, sheet=sheet)
    controller = IsolatedSheetRetry(engine=repo.engine, scope="isolated_test", test_database_path=path,
        retry_fn=adapter)
    yield repo, sheet, adapter, controller
    controller.close()
    repo.engine.dispose()


def run(controller, review=None):
    review = review or controller.review(owner="tester", inventory_id=ID)
    request_id = uuid4().hex
    controller.confirm(owner="tester", inventory_id=ID, request_id=request_id, review_token=review["review_token"])
    for _ in range(200):
        result = controller.status(owner="tester", request_id=request_id)
        if result["status"] != "running":
            return request_id, result
        time.sleep(.005)
    raise AssertionError("Test retry did not finish")


def test_reviewed_append_whole_tab_snapshots_and_exact_cost(setup):
    repo, sheet, adapter, controller = setup
    request_id, result = run(controller)
    assert result["status"] == "succeeded"
    assert sheet.get_all_values()[1][8:11] == ["10.00", "11.30", "receipt-test"]
    before = json.loads((adapter.snapshots / f"{request_id}-retry-before.json").read_text())
    after = json.loads((adapter.snapshots / f"{request_id}-retry-after.json").read_text())
    assert before["sheet"] == [HEADERS] and after["sheet"] == sheet.get_all_values()
    assert repo.get(ID).sheet_sync_status == "synced"
    with pytest.raises(ValueError, match="signed"):
        adapter(ID)


def test_copied_tab_change_invalidates_review_before_claim(setup):
    _, sheet, _, controller = setup
    review = controller.review(owner="tester", inventory_id=ID)
    sheet._rows[0].append("New unrelated column")
    with pytest.raises(ValueError, match="Sheet changed"):
        run(controller, review)
    assert len(sheet.get_all_values()) == 1


def test_pending_listing_retry_changes_only_expected_cells(setup):
    repo, sheet, _, controller = setup
    run(controller)
    original = sheet.get_all_values()
    with repo.engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ID).values(
            status="Consigned", stockx_listing_id="copied-listing", sheet_sync_status="retry_pending",
            sheet_pending_fields="status,stockx_listing_id"))
    _, result = run(controller)
    assert result["status"] == "succeeded"
    expected = [row[:] for row in original]
    expected[1][3] = "Consigned"
    expected[1][11] = "copied-listing"
    assert sheet.get_all_values() == expected


def test_uncertain_append_is_not_replayed_and_stays_pending(setup, monkeypatch):
    repo, sheet, _, controller = setup
    real = sheet.append_copied_row
    calls = []
    def uncertain(row):
        calls.append(1)
        real(row)
        raise RuntimeError("Bearer private")
    monkeypatch.setattr(sheet, "append_copied_row", uncertain)
    review = controller.review(owner="tester", inventory_id=ID)
    request_id, result = run(controller, review)
    assert result["status"] == "needs_review" and repo.get(ID).sheet_sync_status != "synced"
    assert controller.confirm(owner="tester", inventory_id=ID, request_id=request_id,
        review_token=review["review_token"])["status"] == "needs_review"
    assert calls == [1] and len(sheet.get_all_values()) == 2


def test_conflicting_existing_cost_or_identity_cannot_review(setup):
    _, sheet, _, controller = setup
    sheet._rows.append([ID, "Test", "11/01/2026", "Pending", "Footwear", "TEST-01",
                        "Synthetic", "9", "10.00", "99.99", "receipt-test", ""])
    with pytest.raises(ValueError, match="conflicts"):
        controller.review(owner="tester", inventory_id=ID)
