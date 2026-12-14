"""Direct sales use only a separate test database and copied Sales tab."""

from decimal import Decimal
import sqlite3
import threading
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, update

from mobile_app.direct_sale_preview import DirectSaleRequest
from mobile_app.direct_sales import CopiedSalesSheet, FakeListingReader, IsolatedDirectSales
from mobile_app.cartons import IsolatedCartonPacking
from mobile_app.shipping_preview import ShippingRequest
from mobile_app.shipments import IsolatedShipments
from services.database_tables import (
    activity_events, app_sale_items, app_sales, inventory_audit, inventory_units,
)
from services.inventory_repository import InventoryRepository, InventoryUnitInput
from services.phone_inventory import PhoneInventoryRepository, normalize_purchase


ID = "INV-000001"
SOLD_AT = "2026-11-15T14:30:00-05:00"
HEADERS = ["Inventory ID", "Status", "Sale Date", "Platform", "Payout", "Order Number", "Profit", "Total Cost"]


@pytest.fixture
def isolated(tmp_path):
    path = tmp_path / "direct-sales.sqlite3"
    repository = InventoryRepository(path)
    item, _ = repository.create_unit(InventoryUnitInput(
        location="Private seller", purchase_date="11/01/2026", item_type="Footwear",
        product_name="Synthetic pair", style_code="TEST-001", size="9W",
        price_paid=Decimal("100.00"), total_cost=Decimal("120.00")))
    assert item.inventory_id == ID
    repository.mark_sheet_synced(ID, 2)
    with repository.engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ID).values(
            status="Inventory"))
    repository.engine.dispose()
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        yield engine, path
    finally:
        engine.dispose()


def controller(isolated, *, rows=None, statuses=None, sheet=None):
    engine, path = isolated
    copy = sheet or CopiedSalesSheet(rows if rows is not None else [HEADERS[:],
        [ID, "Inventory", "", "", "", "", "=E2-H2", "120.00"]])
    reader = FakeListingReader(statuses)
    return IsolatedDirectSales(engine=engine, scope="isolated_test", test_database_path=path,
                               sheet=copy, listing_reader=reader), copy, reader


def sale(**changes):
    return DirectSaleRequest(ID, SOLD_AT, "200.00", net_received="173.00", **changes)


def saved(engine):
    with engine.connect() as connection:
        return (connection.execute(select(app_sales)).mappings().all(),
                connection.execute(select(app_sale_items)).mappings().all(),
                connection.execute(select(inventory_units).where(
                    inventory_units.c.inventory_id == ID)).mappings().one(),
                connection.execute(select(inventory_audit)).mappings().all(),
                connection.execute(select(activity_events)).mappings().all())


def test_review_confirm_saves_sale_unit_undo_and_activity_before_copied_sheet(isolated):
    sales, copy, reader = controller(isolated)
    before_sheet = copy.get_all_values()
    reviewed = sales.review(owner="preview-owner", sale=sale())
    assert reviewed["scope"] == "isolated_test"
    assert reviewed["preview"]["ready_for_confirmation"] is True, reviewed["preview"]
    request_id = uuid4().hex
    result = sales.confirm(owner="preview-owner", sale=sale(), request_id=request_id,
                           review_token=reviewed["review_token"])
    assert result["inventory_id"] == ID and result["state"] == "sold"
    assert result["mirror_state"] == "synced" and reader.calls == []
    rows, items, unit, audit, events = saved(isolated[0])
    assert len(rows) == len(items) == 1 and len(audit) >= 4
    assert rows[0]["item_price"] == "200.00" and rows[0]["net_received"] == "173.00"
    assert rows[0]["profit"] == "53.00" and rows[0]["channel"] == "direct"
    assert unit["status"] == "Sold" and unit["platform"] == "Direct"
    assert unit["sale_date"] == "11/15/2026" and unit["payout"] == Decimal("173.00")
    assert unit["order_number"] is None and unit["sheet_pending_fields"] is None
    assert len(events) == 2 and all("customer" not in repr(event) for event in events)
    after = copy.get_all_values()
    assert after[0] == before_sheet[0]
    assert after[1][0] == ID and after[1][1:5] == ["Sold", "11/15/2026", "Direct", "173.00"]
    assert after[1][5:] == before_sheet[1][5:]
    assert sales.get_by_request_id(owner="preview-owner", request_id=request_id) == result
    assert sales.get_by_request_id(owner="other-owner", request_id=request_id) is None
    assert sales.confirm(owner="preview-owner", sale=sale(), request_id=request_id,
                         review_token="expired") == result
    assert len(saved(isolated[0])[0]) == 1 and copy.get_all_values() == after


def test_missing_net_saves_db_sale_but_holds_entire_sheet_mirror(isolated):
    sales, copy, _ = controller(isolated)
    before = copy.get_all_values()
    request = DirectSaleRequest(ID, SOLD_AT, "200.00", net_received=None)
    reviewed = sales.review(owner="preview-owner", sale=request)
    assert reviewed["preview"]["profit"] is None
    result = sales.confirm(owner="preview-owner", sale=request,
        request_id=uuid4().hex, review_token=reviewed["review_token"])
    assert result["mirror_state"] == "awaiting_net"
    rows, _, unit, _, events = saved(isolated[0])
    assert rows[0]["net_received"] is None and rows[0]["profit"] is None
    assert unit["status"] == "Sold" and unit["payout"] is None
    assert unit["sheet_pending_fields"] is None and copy.get_all_values() == before
    assert len(events) == 1
    with pytest.raises(ValueError, match="net received"):
        sales.review_sheet_retry(owner="preview-owner", inventory_id=ID)


def test_concurrent_copied_purchase_append_waits_for_sale_whole_tab_check(isolated):
    class ConcurrentCopy(CopiedSalesSheet):
        def __init__(self):
            super().__init__([HEADERS[:], [ID, "Inventory", "", "", "", "", "=E2-H2", "120.00"]])
            self.started = threading.Event()
            self.finished = threading.Event()
            self.worker = None

        def batch_update(self, updates, value_input_option):
            if self.worker is None:
                def append_purchase():
                    self.started.set()
                    self.append_copied_row(["INV-000002", "Inventory", "", "", "", "", "", "100.00"])
                    self.finished.set()
                self.worker = threading.Thread(target=append_purchase)
                self.worker.start()
                assert self.started.wait(1)
            return super().batch_update(updates, value_input_option)

    copied = ConcurrentCopy()
    sales, _, _ = controller(isolated, sheet=copied)
    reviewed = sales.review(owner="preview-owner", sale=sale())
    saved_sale = sales.confirm(owner="preview-owner", sale=sale(), request_id=uuid4().hex,
        review_token=reviewed["review_token"])
    assert saved_sale["mirror_state"] == "synced"
    assert copied.finished.wait(1)
    copied.worker.join(timeout=1)
    assert len(copied.get_all_values()) == 3


def test_linked_listing_must_be_fake_get_inactive_again_at_confirmation(isolated):
    engine = isolated[0]
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ID).values(
            stockx_listing_id="listing-one"))
    sales, copy, reader = controller(isolated, statuses={"listing-one": "inactive"})
    reviewed = sales.review(owner="preview-owner", sale=sale())
    assert reviewed["review_token"] and reader.calls == [(ID, "listing-one")]
    reader.statuses["listing-one"] = "active"
    with pytest.raises(ValueError, match="changed"):
        sales.confirm(owner="preview-owner", sale=sale(), request_id=uuid4().hex,
                      review_token=reviewed["review_token"])
    assert reader.calls == [(ID, "listing-one"), (ID, "listing-one")]
    assert saved(engine)[0] == [] and saved(engine)[2]["status"] == "Inventory"
    assert copy.get_all_values()[1][1] == "Inventory"


def test_existing_order_number_and_stale_unit_block_without_sale(isolated):
    sales, _, _ = controller(isolated)
    reviewed = sales.review(owner="preview-owner", sale=sale())
    with isolated[0].begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ID).values(
            product_name="Different test pair"))
    with pytest.raises(ValueError, match="changed"):
        sales.confirm(owner="preview-owner", sale=sale(), request_id=uuid4().hex,
                      review_token=reviewed["review_token"])
    with isolated[0].begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ID).values(
            order_number="STOCKX-ORDER-ONE"))
    held = sales.review(owner="preview-owner", sale=sale())
    assert held["review_token"] is None
    assert "existing_order_number" in held["preview"]["holds"]
    assert saved(isolated[0])[0] == []


def test_missing_required_payout_header_prevents_any_sheet_cell_write(isolated):
    rows = [[header for header in HEADERS if header != "Payout"],
            [ID, "Inventory", "", "", "", "=E2-H2", "120.00"]]
    sales, copy, _ = controller(isolated, rows=rows)
    before = copy.get_all_values()
    reviewed = sales.review(owner="preview-owner", sale=sale())
    result = sales.confirm(owner="preview-owner", sale=sale(),
        request_id=uuid4().hex, review_token=reviewed["review_token"])
    assert result["mirror_state"] == "needs_review"
    assert copy.get_all_values() == before
    assert saved(isolated[0])[2]["sheet_pending_fields"]


def test_duplicate_copied_sheet_id_stays_pending_without_writing(isolated):
    rows = [HEADERS[:], [ID, "Inventory", "", "", "", "", "=E2-H2", "120.00"],
            [ID, "Inventory", "", "", "", "", "=E3-H3", "120.00"]]
    sales, copy, _ = controller(isolated, rows=rows)
    before = copy.get_all_values()
    reviewed = sales.review(owner="preview-owner", sale=sale())
    result = sales.confirm(owner="preview-owner", sale=sale(),
        request_id=uuid4().hex, review_token=reviewed["review_token"])
    assert result["mirror_state"] == "needs_review"
    assert copy.get_all_values() == before


def test_ambiguous_partial_sheet_reply_is_reviewed_and_retry_never_blindly_rewrites(isolated):
    class PartialReply(CopiedSalesSheet):
        calls = 0
        def batch_update(self, updates, value_input_option):
            self.calls += 1
            super().batch_update(updates[:1], value_input_option)
            raise RuntimeError("Bearer SECRET ambiguous copied Sheet reply")

    copy = PartialReply([HEADERS[:], [ID, "Inventory", "", "", "", "", "=E2-H2", "120.00"]])
    sales, _, _ = controller(isolated, sheet=copy)
    reviewed = sales.review(owner="preview-owner", sale=sale())
    request_id = uuid4().hex
    result = sales.confirm(owner="preview-owner", sale=sale(), request_id=request_id,
                           review_token=reviewed["review_token"])
    assert result["mirror_state"] == "needs_review" and copy.calls == 1
    assert copy.get_all_values()[1][1:5] == ["Sold", "", "", ""]
    assert sales.confirm(owner="preview-owner", sale=sale(), request_id=request_id,
                         review_token="lost") == result
    assert copy.calls == 1
    retry = sales.review_sheet_retry(owner="preview-owner", inventory_id=ID)
    retried = sales.confirm_sheet_retry(owner="preview-owner", inventory_id=ID,
        request_id=uuid4().hex, review_token=retry["review_token"])
    assert retried["mirror_state"] == "needs_review" and copy.calls == 1
    assert saved(isolated[0])[2]["sheet_pending_fields"]
    assert "Bearer SECRET" not in repr(saved(isolated[0])[4])


def test_whole_tab_diff_failure_keeps_sale_pending(isolated):
    class UnexpectedCopiedChange(CopiedSalesSheet):
        def batch_update(self, updates, value_input_option):
            super().batch_update(updates, value_input_option)
            self._rows[2][1] = "Unexpected change"

    copy = UnexpectedCopiedChange([HEADERS[:],
        [ID, "Inventory", "", "", "", "", "=E2-H2", "120.00"],
        ["INV-000002", "Inventory", "", "", "", "", "=E3-H3", "90.00"]])
    sales, _, _ = controller(isolated, sheet=copy)
    reviewed = sales.review(owner="preview-owner", sale=sale())
    result = sales.confirm(owner="preview-owner", sale=sale(),
        request_id=uuid4().hex, review_token=reviewed["review_token"])
    assert result["mirror_state"] == "reconciliation_required"
    assert saved(isolated[0])[2]["sheet_pending_fields"] == "payout,platform,sale_date,status"
    assert copy.get_all_values()[2][1] == "Unexpected change"
    restarted = IsolatedDirectSales(engine=isolated[0], scope="isolated_test",
        test_database_path=isolated[1], sheet=copy, listing_reader=FakeListingReader())
    with pytest.raises(ValueError, match="Reconcile the unexpected"):
        restarted.review_sheet_retry(owner="preview-owner", inventory_id=ID)
    # Even though the target already has all approved values, the incident
    # remains durable and cannot be rebaselined into a successful retry.
    assert restarted._attempt_mirror(sale_id=result["sale_id"], inventory_id=ID) == "reconciliation_required"
    assert saved(isolated[0])[2]["sheet_pending_fields"]


def test_started_sheet_retry_has_no_result_and_reusing_its_id_does_not_write(isolated, monkeypatch):
    class FailingCopy(CopiedSalesSheet):
        def batch_update(self, updates, value_input_option):
            raise RuntimeError("temporary copied Sheet outage")

    copy = FailingCopy([HEADERS[:], [ID, "Inventory", "", "", "", "", "=E2-H2", "120.00"]])
    sales, _, _ = controller(isolated, sheet=copy)
    owner = "preview-owner"
    review = sales.review(owner=owner, sale=sale())
    result = sales.confirm(owner=owner, sale=sale(), request_id=uuid4().hex, review_token=review["review_token"])
    assert result["mirror_state"] == "needs_review"
    retry = sales.review_sheet_retry(owner=owner, inventory_id=ID)
    request_id = uuid4().hex
    arguments = dict(owner=owner, inventory_id=ID, request_id=request_id, review_token=retry["review_token"])
    calls = []

    def interrupted(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("interrupted before recording a result")

    monkeypatch.setattr(sales, "_attempt_mirror", interrupted)
    before = copy.get_all_values()
    with pytest.raises(RuntimeError, match="interrupted"):
        sales.confirm_sheet_retry(**arguments)
    status = sales.get_sheet_retry_by_request_id(owner=owner, request_id=request_id)
    assert status["result_saved"] is False and status["inventory_id"] == ID
    assert sales.confirm_sheet_retry(**arguments) == status
    assert len(calls) == 1 and copy.get_all_values() == before


def test_ambiguous_writer_reply_still_records_unrelated_change_incident(isolated):
    class AmbiguousUnexpectedChange(CopiedSalesSheet):
        def batch_update(self, updates, value_input_option):
            super().batch_update(updates, value_input_option)
            self._rows[2][1] = "Unexpected change"
            raise RuntimeError("Ambiguous copied reply")

    copy = AmbiguousUnexpectedChange([HEADERS[:],
        [ID, "Inventory", "", "", "", "", "=E2-H2", "120.00"],
        ["INV-000002", "Inventory", "", "", "", "", "=E3-H3", "90.00"]])
    sales, _, _ = controller(isolated, sheet=copy)
    reviewed = sales.review(owner="preview-owner", sale=sale())
    result = sales.confirm(owner="preview-owner", sale=sale(),
        request_id=uuid4().hex, review_token=reviewed["review_token"])
    assert result["mirror_state"] == "reconciliation_required"
    with pytest.raises(ValueError, match="Reconcile the unexpected"):
        sales.review_sheet_retry(owner="preview-owner", inventory_id=ID)


def test_copied_sheet_old_value_mismatch_stops_before_any_write(isolated):
    rows = [HEADERS[:], [ID, "On Hold", "", "", "", "", "=E2-H2", "120.00"]]
    sales, copy, _ = controller(isolated, rows=rows)
    before = copy.get_all_values()
    reviewed = sales.review(owner="preview-owner", sale=sale())
    result = sales.confirm(owner="preview-owner", sale=sale(),
        request_id=uuid4().hex, review_token=reviewed["review_token"])
    assert result["mirror_state"] == "needs_review"
    assert copy.get_all_values() == before


def test_retry_preserves_unrelated_pending_after_ambiguous_complete_sale_write(isolated):
    class AmbiguousCompleteWrite(CopiedSalesSheet):
        calls = 0
        def batch_update(self, updates, value_input_option):
            self.calls += 1
            super().batch_update(updates, value_input_option)
            raise RuntimeError("Ambiguous copied reply")

    copy = AmbiguousCompleteWrite([HEADERS[:],
        [ID, "Inventory", "", "", "", "", "=E2-H2", "120.00"]])
    sales, _, _ = controller(isolated, sheet=copy)
    reviewed = sales.review(owner="preview-owner", sale=sale())
    result = sales.confirm(owner="preview-owner", sale=sale(),
        request_id=uuid4().hex, review_token=reviewed["review_token"])
    assert result["mirror_state"] == "needs_review" and copy.calls == 1
    assert copy.get_all_values()[1][1:5] == ["Sold", "11/15/2026", "Direct", "173.00"]
    with isolated[0].begin() as connection:
        connection.execute(update(inventory_units).where(
            inventory_units.c.inventory_id == ID).values(
                sheet_pending_fields="location,min_ask,payout,platform,sale_date,status"))
    retry = sales.review_sheet_retry(owner="preview-owner", inventory_id=ID)
    retried = sales.confirm_sheet_retry(owner="preview-owner", inventory_id=ID,
        request_id=uuid4().hex, review_token=retry["review_token"])
    assert retried["mirror_state"] == "synced" and copy.calls == 1
    assert saved(isolated[0])[2]["sheet_pending_fields"] == "location,min_ask"


def test_unrelated_pending_before_sale_write_blocks_without_flushing_it(isolated):
    class CountingCopy(CopiedSalesSheet):
        calls = 0
        def batch_update(self, updates, value_input_option):
            self.calls += 1
            super().batch_update(updates, value_input_option)

    copy = CountingCopy([HEADERS[:],
        [ID, "On Hold", "", "", "", "", "=E2-H2", "120.00"]])
    sales, _, _ = controller(isolated, sheet=copy)
    reviewed = sales.review(owner="preview-owner", sale=sale())
    result = sales.confirm(owner="preview-owner", sale=sale(),
        request_id=uuid4().hex, review_token=reviewed["review_token"])
    assert result["mirror_state"] == "needs_review" and copy.calls == 0
    copy._rows[1][1] = "Inventory"
    with isolated[0].begin() as connection:
        connection.execute(update(inventory_units).where(
            inventory_units.c.inventory_id == ID).values(
                sheet_pending_fields="location,min_ask,payout,platform,sale_date,status"))
    retry = sales.review_sheet_retry(owner="preview-owner", inventory_id=ID)
    retried = sales.confirm_sheet_retry(owner="preview-owner", inventory_id=ID,
        request_id=uuid4().hex, review_token=retry["review_token"])
    assert retried["mirror_state"] == "needs_review" and copy.calls == 0
    assert saved(isolated[0])[2]["sheet_pending_fields"] == (
        "location,min_ask,payout,platform,sale_date,status")


@pytest.mark.parametrize(("order_number", "total_cost"), [
    ("STOCKX-ORDER-ONE", "120.00"), ("", "130.00"), ("", "N/A"),
])
def test_copied_sheet_order_and_cost_conflicts_block_before_sale_write(
        isolated, order_number, total_cost):
    rows = [HEADERS[:], [ID, "Inventory", "", "", "", order_number,
                        "=E2-H2", total_cost]]
    sales, copy, _ = controller(isolated, rows=rows)
    before = copy.get_all_values()
    reviewed = sales.review(owner="preview-owner", sale=sale())
    result = sales.confirm(owner="preview-owner", sale=sale(),
        request_id=uuid4().hex, review_token=reviewed["review_token"])
    assert result["mirror_state"] == "needs_review"
    assert copy.get_all_values() == before
    assert saved(isolated[0])[2]["sheet_pending_fields"]


@pytest.mark.parametrize("header", ["Order Number", "Total Cost"])
@pytest.mark.parametrize("duplicate", [False, True])
def test_missing_or_duplicate_copied_identity_header_blocks(isolated, header, duplicate):
    headers = HEADERS[:] + ([header] if duplicate else [])
    if not duplicate:
        headers.remove(header)
    row = [ID, "Inventory", "", "", "", "", "=E2-H2", "120.00"]
    rows = [headers, row + ([""] if duplicate else [])]
    sales, copy, _ = controller(isolated, rows=rows)
    before = copy.get_all_values()
    reviewed = sales.review(owner="preview-owner", sale=sale())
    result = sales.confirm(owner="preview-owner", sale=sale(),
        request_id=uuid4().hex, review_token=reviewed["review_token"])
    assert result["mirror_state"] == "needs_review"
    assert copy.get_all_values() == before


@pytest.mark.parametrize(("field", "changed"), [
    ("status", "Inventory"), ("sale_date", "11/16/2026"),
    ("platform", "StockX"), ("payout", Decimal("180.00")),
    ("order_number", "STOCKX-ORDER-ONE"), ("total_cost", Decimal("130.00")),
    ("product_name", "Different pair"), ("stockx_listing_id", "different-listing"),
])
def test_retry_cannot_mirror_mutated_unit_against_immutable_sale(isolated, field, changed):
    sales, copy, _ = controller(isolated, rows=[HEADERS[:],
        [ID, "On Hold", "", "", "", "", "=E2-H2", "120.00"]])
    reviewed = sales.review(owner="preview-owner", sale=sale())
    result = sales.confirm(owner="preview-owner", sale=sale(),
        request_id=uuid4().hex, review_token=reviewed["review_token"])
    assert result["mirror_state"] == "needs_review"
    with isolated[0].begin() as connection:
        connection.execute(update(inventory_units).where(
            inventory_units.c.inventory_id == ID).values(**{field: changed}))
    copy._rows[1][1:5] = ["Sold", "11/15/2026", "Direct", "173.00"]
    retry = sales.review_sheet_retry(owner="preview-owner", inventory_id=ID)
    retried = sales.confirm_sheet_retry(owner="preview-owner", inventory_id=ID,
        request_id=uuid4().hex, review_token=retry["review_token"])
    assert retried["mirror_state"] == "needs_review"
    assert saved(isolated[0])[2]["sheet_pending_fields"]
    with isolated[0].connect() as connection:
        stored = connection.execute(select(app_sales.c.net_received, app_sales.c.profit).where(
            app_sales.c.sale_id == result["sale_id"])).one()
    assert stored == ("173.00", "53.00")


def test_sold_unit_cannot_be_packed_and_sale_record_is_unchanged(isolated):
    sales, _, _ = controller(isolated)
    reviewed = sales.review(owner="preview-owner", sale=sale())
    saved_sale = sales.confirm(owner="preview-owner", sale=sale(),
        request_id=uuid4().hex, review_token=reviewed["review_token"])
    packing = IsolatedCartonPacking(engine=isolated[0], scope="isolated_test",
                                   test_database_path=isolated[1])
    carton = packing.create(owner="preview-owner", label="Test carton", request_id=uuid4().hex)
    with pytest.raises(ValueError, match="Only pairs with Inventory status"):
        packing.confirm_pack(owner="preview-owner", carton_id=carton["carton_id"],
                             inventory_id=ID, request_id=uuid4().hex)
    assert sales.get(owner="preview-owner", sale_id=saved_sale["sale_id"]) == saved_sale


def test_pack_seal_sell_and_record_shipment(isolated):
    sales, _, _ = controller(isolated)
    engine, path = isolated
    owner = "preview-owner"
    options = dict(engine=engine, scope="isolated_test", test_database_path=path)
    packing = IsolatedCartonPacking(**options)
    carton_id = packing.create(owner=owner, label="For shipping", request_id=uuid4().hex)["carton_id"]
    packing.confirm_pack(owner=owner, carton_id=carton_id, inventory_id=ID, request_id=uuid4().hex)
    assert "unit_in_carton" in sales.review(owner=owner, sale=sale())["preview"]["holds"]
    packing.confirm_seal(owner=owner, carton_id=carton_id, request_id=uuid4().hex, expected_inventory_ids=[ID])
    assert "unit_in_carton" in sales.review(owner="other-owner", sale=sale())["preview"]["holds"]
    reviewed = sales.review(owner=owner, sale=sale())
    result = sales.confirm(owner=owner, sale=sale(), request_id=uuid4().hex, review_token=reviewed["review_token"])
    shipments = IsolatedShipments(**options)
    shipment = ShippingRequest(ID, result["sale_id"], carton_id, "labelled", "Test Carrier", None, "TEST-1234")
    review = shipments.review(owner=owner, shipment=shipment)
    assert shipments.confirm(owner=owner, shipment=shipment, request_id=uuid4().hex,
                             review_token=review["review_token"])["state"] == "labelled"


def test_live_scope_and_non_copy_adapters_are_refused(isolated):
    engine, path = isolated
    copy = CopiedSalesSheet([HEADERS[:], [ID, "Inventory", "", "", "", ""]])
    with pytest.raises(ValueError, match="isolated"):
        IsolatedDirectSales(engine=engine, scope="production", test_database_path=path,
                            sheet=copy, listing_reader=FakeListingReader())
    with pytest.raises(ValueError, match="only Sheet"):
        IsolatedDirectSales(engine=engine, scope="isolated_test", test_database_path=path,
                            sheet=object(), listing_reader=FakeListingReader())


def test_real_phone_purchase_stays_ineligible_until_copied_sheet_intake_is_completed(tmp_path):
    path = tmp_path / "phone-purchase.sqlite3"
    phone = PhoneInventoryRepository(path)
    purchase = normalize_purchase({
        "request_id": str(uuid4()), "product_name": "Synthetic phone purchase",
        "style_code": "TEST-001", "size": "9W", "size_system": "US women",
        "item_type": "Footwear", "retailer": "Test retailer", "location": "Shelf A",
        "purchase_date": "2026-11-15", "price_paid": "100.00", "total_cost": "120.00",
        "currency": "CAD", "quantity": 1, "gtin": "0012345678905",
    })
    reviewed = phone.review(purchase)
    ids, created = phone.confirm(purchase, reviewed["snapshot"])
    assert created and ids == [ID]
    phone.engine.dispose()
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    sales = IsolatedDirectSales(engine=engine, scope="isolated_test", test_database_path=path,
        sheet=CopiedSalesSheet([HEADERS[:]]), listing_reader=FakeListingReader())
    try:
        result = sales.review(owner="preview-owner", sale=sale())
        assert result["review_token"] is None
        assert "prior_sheet_sync_pending" in result["preview"]["holds"]
        assert saved(engine)[0] == []
    finally:
        engine.dispose()


def test_awaiting_net_review_completion_and_retry(isolated):
    sales, copy, _ = controller(isolated)
    before = copy.get_all_values()
    request = DirectSaleRequest(ID, SOLD_AT, "200.00", net_received=None)
    reviewed = sales.review(owner="preview-owner", sale=request)
    sales.confirm(owner="preview-owner", sale=request, request_id=uuid4().hex, review_token=reviewed["review_token"])
    net = sales.review_net(owner="preview-owner", inventory_id=ID, net_received="173.00")
    assert net["profit"] == "53.00"
    request_id = uuid4().hex
    result = sales.confirm_net(owner="preview-owner", inventory_id=ID, net_received="173.00", request_id=request_id, review_token=net["review_token"])
    assert sales.confirm_net(owner="preview-owner", inventory_id=ID, net_received="173.00", request_id=request_id, review_token="expired") == result
    assert sales.get_net_request(owner="preview-owner", request_id=request_id) == result
    assert copy.get_all_values() == before
    rows, _, unit, _, _ = saved(isolated[0])
    assert rows[0]["net_received"] == "173.00" and rows[0]["profit"] == "53.00"
    assert unit["payout"] == Decimal("173.00") and rows[0]["mirror_state"] == "pending"
    retry = sales.review_sheet_retry(owner="preview-owner", inventory_id=ID)
    assert sales.confirm_sheet_retry(owner="preview-owner", inventory_id=ID, request_id=uuid4().hex,
        review_token=retry["review_token"])["mirror_state"] == "synced"


def test_net_stale_or_missing_does_not_write(isolated):
    sales, _, _ = controller(isolated)
    sale_request = DirectSaleRequest(ID, SOLD_AT, "200.00", net_received=None)
    review = sales.review(owner="preview-owner", sale=sale_request)
    sales.confirm(owner="preview-owner", sale=sale_request, request_id=uuid4().hex, review_token=review["review_token"])
    with pytest.raises(ValueError):
        sales.review_net(owner="preview-owner", inventory_id=ID, net_received=None)
    review = sales.review_net(owner="preview-owner", inventory_id=ID, net_received="1.00")
    with isolated[0].begin() as c:
        c.execute(update(inventory_units).where(inventory_units.c.inventory_id == ID).values(product_name="Changed"))
    with pytest.raises(ValueError, match="changed"):
        sales.confirm_net(owner="preview-owner", inventory_id=ID, net_received="1.00", request_id=uuid4().hex, review_token=review["review_token"])
    assert saved(isolated[0])[0][0]["net_received"] is None
