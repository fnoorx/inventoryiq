from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, update

from mobile_app.direct_sale_preview import DirectSaleRequest
from mobile_app.direct_sales import CopiedSalesSheet, FakeListingReader, IsolatedDirectSales
from mobile_app.isolated_receiving import IsolatedReceiving
from mobile_app.isolated_sheet_intake import IsolatedSheetIntake
from services.database_tables import activity_events, inventory_audit, inventory_units
from services.phone_inventory import PhoneInventoryRepository, normalize_purchase
from tests.mobile_app.test_isolated_sheet_intake import HEADERS


@pytest.fixture
def flow(tmp_path):
    path = tmp_path / "phone.db"
    repo = PhoneInventoryRepository(path)
    purchase = normalize_purchase({"request_id": str(uuid4()), "product_name": "Test shoe",
        "style_code": "TEST-1", "size": "9W", "item_type": "Footwear", "retailer": "Test",
        "location": "Test shelf", "purchase_date": "2026-11-01", "price_paid": "0.10",
        "total_cost": "0.13", "currency": "CAD", "quantity": 1,
        "receipt_reference": "test receipt"})
    review = repo.review(purchase)
    ids, _ = repo.confirm(purchase, review["snapshot"])
    # Receiving still handles older units that were created as Pending.
    with repo.engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ids[0])
                           .values(status="Pending"))
    sheet = CopiedSalesSheet([HEADERS[:]])
    intake = IsolatedSheetIntake(repository=repo, scope="isolated_test", test_database_path=path, sheet=sheet)
    assert intake.mirror_purchase(purchase["request_id"])[0]["state"] == "synced"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    receiving = IsolatedReceiving(engine=engine, scope="isolated_test", test_database_path=path, sheet=sheet)
    yield repo, engine, path, ids[0], sheet, receiving
    engine.dispose()
    repo.engine.dispose()


def test_receive_legacy_pending_unit_then_sell_and_recover_lost_response(flow):
    repo, engine, path, ident, sheet, receiver = flow
    assert repo.get(ident).status == "Pending"
    review = receiver.review(owner="tester", inventory_id=ident)
    request_id = uuid4().hex
    result = receiver.confirm(owner="tester", inventory_id=ident, request_id=request_id,
        review_token=review["review_token"], physical_possession=True)
    assert result == {"request_id": request_id, "inventory_id": ident, "status": "Inventory", "mirror_state": "synced"}
    restarted = IsolatedReceiving(engine=engine, scope="isolated_test", test_database_path=path, sheet=sheet)
    assert restarted.get_by_request_id(owner="tester", request_id=request_id) == result
    assert restarted.confirm(owner="tester", inventory_id=ident, request_id=request_id,
        review_token="lost", physical_possession=True) == result
    assert sheet.get_all_values()[1][3] == "Inventory"
    with engine.connect() as connection:
        assert len(connection.execute(select(inventory_audit).where(inventory_audit.c.source == "app_receiving")).all()) == 1
        assert len(connection.execute(select(activity_events).where(activity_events.c.event_key.like("receiving:%"))).all()) == 2
    sales = IsolatedDirectSales(engine=engine, scope="isolated_test", test_database_path=path,
                               sheet=sheet, listing_reader=FakeListingReader())
    sale = DirectSaleRequest(ident, "2026-11-15T14:30:00-05:00", "2.00", net_received="1.50")
    reviewed = sales.review(owner="tester", sale=sale)
    assert reviewed["preview"]["ready_for_confirmation"]
    assert sales.confirm(owner="tester", sale=sale, request_id=uuid4().hex,
        review_token=reviewed["review_token"])["mirror_state"] == "synced"


def test_stale_review_and_explicit_possession(flow):
    _, engine, _, ident, sheet, receiver = flow
    review = receiver.review(owner="tester", inventory_id=ident)
    with pytest.raises(ValueError, match="possession"):
        receiver.confirm(owner="tester", inventory_id=ident, request_id=uuid4().hex,
                         review_token=review["review_token"], physical_possession=False)
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(location="changed"))
    with pytest.raises(ValueError, match="changed"):
        receiver.confirm(owner="tester", inventory_id=ident, request_id=uuid4().hex,
                         review_token=review["review_token"], physical_possession=True)
    assert sheet.get_all_values()[1][3] == "Pending"


def test_conflicting_sheet_stays_pending_and_duplicate_is_blocked(flow):
    repo, engine, _, ident, sheet, receiver = flow
    review = receiver.review(owner="tester", inventory_id=ident)
    with sheet._lock:
        sheet._rows[1][9] = "999.00"
    before = sheet.get_all_values()
    result = receiver.confirm(owner="tester", inventory_id=ident, request_id=uuid4().hex,
                              review_token=review["review_token"], physical_possession=True)
    assert result["mirror_state"] == "needs_review"
    assert sheet.get_all_values() == before
    assert repo.get(ident).status == "Inventory" and repo.get(ident).pending_sheet_fields == ("status",)
    with pytest.raises(ValueError, match="eligible"):
        receiver.review(owner="tester", inventory_id=ident)


@pytest.mark.parametrize("retry", [False, True])
def test_receiving_without_reference_header_accepts_formatted_money_and_date(flow, retry):
    repo, engine, _, ident, sheet, receiver = flow
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(receipt_reference=""))
    with sheet._lock:
        index = sheet._rows[0].index("Receipt Reference")
        for row in sheet._rows:
            row.pop(index)
        sheet._rows[1][2] = "2026-11-01"
        sheet._rows[1][8] = "$0.10"
        sheet._rows[1][9] = "$0.13"
        if retry:
            sheet._rows[1][9] = "$9.99"
    review = receiver.review(owner="tester", inventory_id=ident)
    result = receiver.confirm(owner="tester", inventory_id=ident, request_id=uuid4().hex,
                              review_token=review["review_token"], physical_possession=True)
    if retry:
        assert result["mirror_state"] == "needs_review"
        with sheet._lock:
            sheet._rows[1][9] = "$0.13"
        reviewed = receiver.review_sheet_retry(owner="tester", inventory_id=ident)
        result = receiver.confirm_sheet_retry(owner="tester", inventory_id=ident, request_id=uuid4().hex,
                                              review_token=reviewed["review_token"])
    assert result["mirror_state"] == "synced"
    assert sheet.get_all_values()[1][3] == "Inventory"
    assert repo.get(ident).pending_sheet_fields == ()


def test_missing_reference_column_blocks_nonblank_reference_before_database_write(flow):
    repo, _, _, ident, sheet, receiver = flow
    with sheet._lock:
        index = sheet._rows[0].index("Receipt Reference")
        for row in sheet._rows:
            row.pop(index)
    before = sheet.get_all_values()
    review = receiver.review(owner="tester", inventory_id=ident)
    with pytest.raises(ValueError, match="nonblank receipt reference"):
        receiver.confirm(owner="tester", inventory_id=ident, request_id=uuid4().hex,
                         review_token=review["review_token"], physical_possession=True)
    assert repo.get(ident).status == "Pending"
    assert sheet.get_all_values() == before


def test_reviewed_retry_recovers_old_status_without_repeating_receipt(flow):
    repo, engine, path, ident, sheet, receiver = flow
    reviewed = receiver.review(owner="tester", inventory_id=ident)
    with sheet._lock:
        sheet._rows[1][9] = "wrong"
    received = receiver.confirm(owner="tester", inventory_id=ident, request_id=uuid4().hex,
        review_token=reviewed["review_token"], physical_possession=True)
    assert received["mirror_state"] == "needs_review"
    with sheet._lock:
        sheet._rows[1][9] = "0.13"
    retry_review = receiver.review_sheet_retry(owner="tester", inventory_id=ident)
    retry_id = uuid4().hex
    result = receiver.confirm_sheet_retry(owner="tester", inventory_id=ident, request_id=retry_id,
                                           review_token=retry_review["review_token"])
    assert result["mirror_state"] == "synced" and repo.get(ident).pending_sheet_fields == ()
    restarted = IsolatedReceiving(engine=engine, scope="isolated_test", test_database_path=path, sheet=sheet)
    assert restarted.get_sheet_retry_by_request_id(owner="tester", request_id=retry_id) == result
    assert restarted.confirm_sheet_retry(owner="tester", inventory_id=ident, request_id=retry_id,
                                         review_token="lost") == result
    with engine.connect() as connection:
        assert len(connection.execute(select(inventory_audit).where(inventory_audit.c.source == "app_receiving")).all()) == 1
    sales = IsolatedDirectSales(engine=engine, scope="isolated_test", test_database_path=path,
                               sheet=sheet, listing_reader=FakeListingReader())
    sale = DirectSaleRequest(ident, "2026-11-15T14:30:00-05:00", "2.00", net_received="1.50")
    assert sales.review(owner="tester", sale=sale)["preview"]["ready_for_confirmation"]


def test_retry_accepts_already_written_status_and_preserves_other_pending(flow):
    repo, engine, _, ident, sheet, receiver = flow
    reviewed = receiver.review(owner="tester", inventory_id=ident)
    with sheet._lock:
        sheet._rows[1][9] = "wrong"
    receiver.confirm(owner="tester", inventory_id=ident, request_id=uuid4().hex,
                     review_token=reviewed["review_token"], physical_possession=True)
    with sheet._lock:
        sheet._rows[1][9] = "0.13"
        sheet._rows[1][3] = "Inventory"
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(
            sheet_pending_fields="payout,status"))
    before = sheet.get_all_values()
    reviewed = receiver.review_sheet_retry(owner="tester", inventory_id=ident)
    result = receiver.confirm_sheet_retry(owner="tester", inventory_id=ident, request_id=uuid4().hex,
                                           review_token=reviewed["review_token"])
    assert result["mirror_state"] == "synced" and sheet.get_all_values() == before
    assert repo.get(ident).pending_sheet_fields == ("payout",)


def test_retry_rejects_stale_sheet_and_conflicting_or_duplicate_id(flow):
    _, _, _, ident, sheet, receiver = flow
    reviewed = receiver.review(owner="tester", inventory_id=ident)
    with sheet._lock:
        sheet._rows[1][9] = "wrong"
    receiver.confirm(owner="tester", inventory_id=ident, request_id=uuid4().hex,
                     review_token=reviewed["review_token"], physical_possession=True)
    with pytest.raises(ValueError, match="conflicts"):
        receiver.review_sheet_retry(owner="tester", inventory_id=ident)
    with sheet._lock:
        sheet._rows[1][9] = "0.13"
    retry = receiver.review_sheet_retry(owner="tester", inventory_id=ident)
    with sheet._lock:
        sheet._rows[1][1] = "changed"
    with pytest.raises(ValueError, match="changed"):
        receiver.confirm_sheet_retry(owner="tester", inventory_id=ident, request_id=uuid4().hex,
                                      review_token=retry["review_token"])
    with sheet._lock:
        sheet._rows[1][1] = "Test shelf"
        sheet._rows.append(sheet._rows[1][:])
    with pytest.raises(ValueError, match="duplicated"):
        receiver.review_sheet_retry(owner="tester", inventory_id=ident)


def test_unexpected_tab_mutation_during_retry_requires_reconciliation(flow, monkeypatch):
    repo, _, _, ident, sheet, receiver = flow
    review = receiver.review(owner="tester", inventory_id=ident)
    with sheet._lock:
        sheet._rows[1][9] = "wrong"
    receiver.confirm(owner="tester", inventory_id=ident, request_id=uuid4().hex,
                     review_token=review["review_token"], physical_possession=True)
    with sheet._lock:
        sheet._rows[1][9] = "0.13"
    retry = receiver.review_sheet_retry(owner="tester", inventory_id=ident)
    original = sheet.batch_update
    def bad_write(updates, value_input_option):
        original(updates, value_input_option)
        with sheet._lock:
            sheet._rows[1][12] = "unexpected"
    monkeypatch.setattr(sheet, "batch_update", bad_write)
    result = receiver.confirm_sheet_retry(owner="tester", inventory_id=ident, request_id=uuid4().hex,
                                           review_token=retry["review_token"])
    assert result["mirror_state"] == "needs_review"
    assert "status" in repo.get(ident).pending_sheet_fields
    with pytest.raises(ValueError, match="eligible"):
        receiver.review_sheet_retry(owner="tester", inventory_id=ident)
