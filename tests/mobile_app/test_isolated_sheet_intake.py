from uuid import uuid4

import pytest
from sqlalchemy import create_engine, update

from mobile_app.direct_sale_preview import DirectSaleRequest
from mobile_app.direct_sales import CopiedSalesSheet, FakeListingReader, IsolatedDirectSales
from mobile_app.isolated_sheet_intake import IsolatedSheetIntake
from services.database_tables import inventory_units
from services.phone_inventory import PhoneInventoryRepository, normalize_purchase


HEADERS = ["Inventory ID", "Location", "Purchase Date", "Status", "Item Type", "Style Code",
           "Product Name", "Size", "Price Paid", "Total Cost", "Receipt Reference",
           "Sale Date", "Platform", "Payout", "Order Number", "Profit"]


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "phone.db"
    repo = PhoneInventoryRepository(path)
    purchase = normalize_purchase({"request_id": str(uuid4()), "product_name": "Test shoe",
        "style_code": "TEST-1", "size": "9W", "item_type": "Footwear", "retailer": "Test",
        "location": "Test shelf", "purchase_date": "2026-11-01", "price_paid": "0.10",
        "total_cost": "0.13", "currency": "CAD", "quantity": 2,
        "receipt_reference": "receipt-test"})
    review = repo.review(purchase)
    ids, _ = repo.confirm(purchase, review["snapshot"])
    sheet = CopiedSalesSheet([HEADERS[:]])
    adapter = IsolatedSheetIntake(repository=repo, scope="isolated_test", test_database_path=path, sheet=sheet)
    yield repo, purchase, ids, sheet, adapter, path
    repo.engine.dispose()


def test_real_purchase_mirrors_exact_cost_reference_and_id_once(setup):
    repo, purchase, ids, sheet, adapter, _ = setup
    result = adapter.mirror_purchase(purchase["request_id"])
    assert [r["state"] for r in result] == ["synced", "synced"]
    rows = sheet.get_all_values()
    assert [r[0] for r in rows[1:]] == ids
    assert all(r[6] == "TEST SHOE" for r in rows[1:])
    assert all(repo.get(i).product_name == "Test shoe" for i in ids)
    assert all(r[8:11] == ["0.10", "0.13", "receipt-test"] for r in rows[1:])
    assert adapter.mirror_purchase(purchase["request_id"]) == result
    assert sheet.get_all_values() == rows
    assert all(repo.get(i).sheet_sync_status == "synced" for i in ids)


def test_lost_success_retries_by_id_and_conflict_does_not_overwrite(setup):
    repo, purchase, ids, sheet, adapter, _ = setup
    adapter.mirror_purchase(purchase["request_id"])
    with repo.engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ids[0]).values(
            sheet_sync_status="pending", sheet_row=None))
    assert adapter.mirror_purchase(purchase["request_id"])[0]["state"] == "synced"
    with sheet._lock:
        sheet._rows[1][9] = "99.00"
    before = sheet.get_all_values()
    assert adapter.mirror_purchase(purchase["request_id"])[0]["state"] == "needs_review"
    assert sheet.get_all_values() == before
    assert repo.get(ids[0]).sheet_sync_status == "retry_pending"

    # A previously synced unit is no longer eligible for direct-sale review.
    with repo.engine.begin() as connection:
        connection.execute(update(inventory_units).where(
            inventory_units.c.inventory_id == ids[0]).values(status="Inventory"))
    engine = create_engine(f"sqlite:///{repo.database_path.as_posix()}")
    try:
        sales = IsolatedDirectSales(engine=engine, scope="isolated_test",
            test_database_path=repo.database_path, sheet=sheet, listing_reader=FakeListingReader())
        sale = DirectSaleRequest(ids[0], "2026-11-15T14:30:00-05:00", "2.00", net_received="1.50")
        review = sales.review(owner="tester", sale=sale)
        assert "prior_sheet_sync_pending" in review["preview"]["holds"]
        assert not review["preview"]["ready_for_confirmation"]
    finally:
        engine.dispose()


def test_duplicate_id_or_missing_header_blocks_target_without_writes(setup):
    _, purchase, ids, sheet, adapter, _ = setup
    row = [""] * len(HEADERS)
    row[0] = ids[0]
    with sheet._lock:
        sheet._rows.extend([row[:], row[:]])
    assert adapter.mirror_purchase(purchase["request_id"])[0]["state"] == "needs_review"
    with sheet._lock:
        sheet._rows[0][10] = "missing"
    before = sheet.get_all_values()
    assert all(r["state"] == "needs_review" for r in adapter.mirror_purchase(purchase["request_id"]))
    assert sheet.get_all_values() == before


def test_mirrored_purchase_can_proceed_to_sale_after_inventory_transition(setup):
    repo, purchase, ids, sheet, adapter, path = setup
    # The actual workflow must explicitly move Pending to Inventory first.
    with repo.engine.begin() as connection:
        connection.execute(update(inventory_units).values(status="Inventory"))
    assert all(r["state"] == "synced" for r in adapter.mirror_purchase(purchase["request_id"]))
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    sales = IsolatedDirectSales(engine=engine, scope="isolated_test", test_database_path=path,
                                sheet=sheet, listing_reader=FakeListingReader())
    sale = DirectSaleRequest(ids[0], "2026-11-15T14:30:00-05:00", "2.00", net_received="1.50")
    review = sales.review(owner="tester", sale=sale)
    assert review["preview"]["ready_for_confirmation"]
    result = sales.confirm(owner="tester", sale=sale, request_id=uuid4().hex, review_token=review["review_token"])
    assert result["mirror_state"] == "synced"
    assert sheet.get_all_values()[1][9:11] == ["0.13", "receipt-test"]


def test_rejects_nonisolated_scope_and_arbitrary_sheet(setup):
    repo, _, _, sheet, _, path = setup
    with pytest.raises(ValueError):
        IsolatedSheetIntake(repository=repo, scope="production", test_database_path=path, sheet=sheet)
    with pytest.raises(ValueError):
        IsolatedSheetIntake(repository=repo, scope="isolated_test", test_database_path=path, sheet=object())
