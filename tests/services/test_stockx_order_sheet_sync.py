from decimal import Decimal

import pytest

from services.inventory_repository import FieldChange, InventoryRepository, InventoryUnitInput
from services.processed_order_repository import ProcessedOrderRepository
from services.stockx_order_sheet_sync import (
    ACTIVE_PAYOUT_READY_STATUSES,
    HISTORICAL_COMPLETED_STATUS,
    format_stockx_sale_date,
    history_lookback_dates,
    iter_payout_ready_orders,
    normalize_sheet_date,
    normalize_size,
    order_needs_detail,
    order_sheet_payload,
    split_sheet_style_codes,
    stockx_search_url,
    stockx_platform,
    sheet_style_matches,
    sync_stockx_payout_ready_orders,
)
from services.stockx_selling import StockxReadError


HEADERS = [
    "Location", "Purchase Date", "Sale Date", "Status", "Platform", "Item Type", "Style Code",
    "Product Name", "Size", "Price Paid", "Total Cost", "Payout", "Profit", "Margin", "Notes",
    "Inventory ID", "Floor Override", "Order Number", "StockX Listing ID",
]
COLUMN = {name: index for index, name in enumerate(HEADERS)}


class FakeSheet:
    """Cells by A1 address; ``fail_writes`` makes the next N writes raise."""

    def __init__(self, rows, fail_writes=0):
        self.rows = [list(row) for row in rows]
        self.batch_updates = []
        self.options = []
        self.fail_writes = fail_writes

    def get_all_values(self):
        return [list(row) for row in self.rows]

    def col_values(self, column):
        return [row[column - 1] if len(row) >= column else "" for row in self.rows]

    def batch_update(self, updates, **options):
        if self.fail_writes:
            self.fail_writes -= 1
            raise RuntimeError("Sheets API 503")
        self.batch_updates.append(updates)
        self.options.append(options)
        for update in updates:
            letters = "".join(c for c in update["range"] if c.isalpha())
            number = int("".join(c for c in update["range"] if c.isdigit()))
            column = 0
            for c in letters:
                column = column * 26 + ord(c) - 64
            row = self.rows[number - 1]
            row.extend([""] * (column - len(row)))
            row[column - 1] = update["values"][0][0]

    def cell(self, inventory_id, header):
        row = next(r for r in self.rows if r[COLUMN["Inventory ID"]] == inventory_id)
        return row[COLUMN[header]]


class FakeReader:
    """Single-listing reads: a dict, or an exception to raise."""

    def __init__(self, listings=None):
        self.listings = listings or {}
        self.requests_made = 0

    def listing(self, listing_id):
        self.requests_made += 1
        value = self.listings[listing_id]
        if isinstance(value, Exception):
            raise value
        return value


def add_unit(repository, number, status, *, bought="01/01/2026", style="ZZ0014-902", size="7",
             listing_id=None, price=20):
    inventory_id = f"INV-{number:06d}"
    repository.import_unit(
        inventory_id,
        InventoryUnitInput(
            location="S2", purchase_date=bought, item_type="Footwear", style_code=style,
            product_name="Shoe", size=size, cost=price, status=status,
        ),
        sheet_row=number + 1,
    )
    if listing_id:
        repository.apply_field_changes(
            {inventory_id: [FieldChange("stockx_listing_id", None, listing_id)]}, source="test"
        )
    return inventory_id


def sheet_from(repository, order=None):
    """A Sheet holding every unit, in ``order`` of inventory IDs when given."""

    units = {unit.inventory_id: unit for unit in repository.list_units()}
    rows = [HEADERS]
    for inventory_id in order or sorted(units):
        unit = units[inventory_id]
        row = [""] * len(HEADERS)
        for header, value in (
            ("Purchase Date", unit.purchase_date), ("Status", unit.status),
            ("Style Code", unit.style_code), ("Size", unit.size), ("Inventory ID", inventory_id),
            ("StockX Listing ID", unit.stockx_listing_id or ""),
        ):
            row[COLUMN[header]] = value
        rows.append(row)
    return FakeSheet(rows)


def sale(number, *, inventory_type="FLEX", style="ZZ0014-902", size="7",
         created="2026-07-01T14:00:00.000Z", payout="120.55"):
    return {
        "orderNumber": number,
        "createdAt": created,
        "inventoryType": inventory_type,
        "product": {"styleId": style, "productName": "Brand Shoe", "productId": "p-1"},
        "variant": {"variantValue": size},
        "payout": {"totalPayout": payout},
    }


def listing_status(status, order_number=None):
    data = {"status": status}
    if order_number:
        data["order"] = {"orderNumber": order_number}
    return data


@pytest.fixture
def repository(tmp_path):
    return InventoryRepository(tmp_path / "inventory.db")


def run(repository, sheet, orders, reader=None):
    return sync_stockx_payout_ready_orders(
        sheet=sheet,
        orders=orders,
        database_path=repository.database_path,
        inventory_repository=repository,
        listing_reader=reader or FakeReader(),
    )


def sold(result):
    return {update.order_number: update.inventory_id for update in result.updated}


def test_repeat_poll_reads_only_headers_and_never_loads_inventory(repository, monkeypatch):
    unit = add_unit(repository, 1, "Sold")
    repository.apply_field_changes({unit: [FieldChange("order_number", None, "linked")]}, source="test")
    ProcessedOrderRepository(repository.database_path).add("processed")
    sheet = sheet_from(repository)
    sheet.row_values = lambda n: sheet.rows[n - 1]

    def unexpected_read():
        pytest.fail("repeat poll read all rows")

    sheet.get_all_values = unexpected_read
    monkeypatch.setattr(repository, "list_units", unexpected_read)
    monkeypatch.setattr(repository, "list_units_without_order", unexpected_read)
    result = run(repository, sheet, [sale("linked"), sale("processed"), sale("linked", payout="")])
    assert result.already_processed == ["linked", "processed"]
    assert result.missing_data == [{"order_number": "linked", "reason": "missing payout"}]


def test_duplicate_orders_within_and_across_batches_sell_only_once(repository):
    add_unit(repository, 1, "Consigned")
    add_unit(repository, 2, "Consigned")
    result = run(repository, sheet_from(repository), (sale("02-AAA") for _ in range(102)))
    assert len(result.updated) == 1 and len(result.already_processed) == 101
    assert repository.get("INV-000002").order_number is None


def test_a_sale_is_saved_in_the_database_then_written_to_its_row_by_inventory_id(repository):
    add_unit(repository, 1, "Consigned")
    add_unit(repository, 2, "Consigned", style="ZZ0001-903")
    # The unit's row is not where its sheet_row says: rows are found by ID.
    sheet = sheet_from(repository, order=["INV-000002", "INV-000001"])

    result = run(repository, sheet, [sale("02-AAA")])

    unit = repository.get("INV-000001")
    assert (unit.status, unit.sale_date, unit.payout, unit.platform, unit.order_number) == (
        "Sold", "07/01/2026", Decimal("120.55"), "StockX Flex", "02-AAA",
    )
    assert unit.sheet_pending_fields is None
    assert ProcessedOrderRepository(repository.database_path).list_order_numbers() == {"02-AAA"}
    assert [sheet.cell("INV-000001", h) for h in ("Status", "Sale Date", "Payout", "Order Number")] == [
        "Sold", "07/01/2026", "120.55", "02-AAA",
    ]
    assert sheet.cell("INV-000002", "Status") == "Consigned"
    assert sheet.options == [{"value_input_option": "USER_ENTERED"}]
    assert result.updated[0].profit == Decimal("120.55") - unit.total_cost


def test_sale_dates_are_toronto_dates():
    # 02:30 UTC on July 2 is 22:30 on July 1 in Toronto.
    assert format_stockx_sale_date("2026-07-02T02:30:00Z") == "2026-07-01"
    assert format_stockx_sale_date("2026-07-02T05:00:00Z") == "2026-07-02"


def test_a_sale_goes_to_the_unit_whose_listing_sold(repository):
    add_unit(repository, 1, "Consigned", listing_id="L-1")
    add_unit(repository, 2, "Consigned", listing_id="L-2")
    reader = FakeReader({"L-1": listing_status("ACTIVE"), "L-2": listing_status("MATCHED", "02-AAA")})

    result = run(repository, sheet_from(repository), [sale("02-AAA")], reader)

    assert sold(result) == {"02-AAA": "INV-000002"}
    assert result.updated[0].matched_by == "listing ID"
    assert repository.get("INV-000001").status == "Consigned"


@pytest.mark.parametrize(("inventory_type", "expected"), [("FLEX", "INV-000002"), ("STANDARD", "INV-000001")])
def test_the_order_type_picks_the_status(repository, inventory_type, expected):
    add_unit(repository, 1, "Inventory", bought="01/01/2026")
    add_unit(repository, 2, "Consigned", bought="03/01/2026")

    result = run(repository, sheet_from(repository), [sale("04-AAA", inventory_type=inventory_type)])

    assert sold(result) == {"04-AAA": expected}
    assert result.updated[0].status_note == ""


def test_the_other_status_is_used_only_when_nothing_else_is_left_and_flagged(repository):
    add_unit(repository, 1, "Inventory")

    result = run(repository, sheet_from(repository), [sale("02-AAA", inventory_type="FLEX")])

    assert sold(result) == {"02-AAA": "INV-000001"}
    assert result.updated[0].status_note == "was Inventory; check Status"


def test_without_a_listing_match_the_earliest_purchase_is_sold(repository):
    add_unit(repository, 1, "Consigned", bought="03/05/2026")
    add_unit(repository, 2, "Consigned", bought="01/20/2026")

    result = run(repository, sheet_from(repository), [sale("02-AAA")])

    assert sold(result) == {"02-AAA": "INV-000002"}
    assert result.updated[0].matched_by == "style and size"


def test_live_listings_are_skipped_and_a_gone_listing_frees_its_unit(repository):
    add_unit(repository, 1, "Consigned", bought="01/01/2026", listing_id="L-1")
    add_unit(repository, 2, "Consigned", bought="02/01/2026", listing_id="L-2")
    add_unit(repository, 3, "Consigned", bought="03/01/2026", listing_id="L-3")
    reader = FakeReader({
        "L-1": listing_status("ACTIVE"),
        "L-2": listing_status("DELETED"),
        "L-3": listing_status("COMPLETED", "02-OTHER"),
    })

    result = run(repository, sheet_from(repository), [sale("02-AAA")], reader)

    assert sold(result) == {"02-AAA": "INV-000002"}


def test_an_unreadable_listing_saves_nothing_and_retries(repository):
    add_unit(repository, 1, "Consigned", listing_id="L-1")
    add_unit(repository, 2, "Consigned")
    reader = FakeReader({"L-1": StockxReadError("GET /selling/listings/L-1 returned 503")})

    result = run(repository, sheet_from(repository), [sale("02-AAA")], reader)

    assert result.updated == []
    assert "will retry" in result.unmatched[0]["reason"]
    assert repository.get("INV-000002").status == "Consigned"
    assert ProcessedOrderRepository(repository.database_path).list_order_numbers() == set()


@pytest.mark.parametrize("status", ["On Hold", "Personal", "Sold", ""])
def test_units_that_are_not_for_sale_never_receive_a_sale(repository, status):
    add_unit(repository, 1, status or "Unknown")

    result = run(repository, sheet_from(repository), [sale("02-AAA")])

    assert result.updated == []
    assert result.unmatched[0]["reason"] == "no Inventory, Consigned or Pending unit of this style and size"


def test_a_failed_sheet_write_is_retried_and_the_sale_is_never_recorded_twice(repository):
    add_unit(repository, 1, "Consigned")
    add_unit(repository, 2, "Consigned")
    sheet = sheet_from(repository)
    sheet.fail_writes = 1

    first = run(repository, sheet, [sale("02-AAA")])

    assert sold(first) == {"02-AAA": "INV-000001"} and first.updated[0].sheet_written is False
    assert repository.get("INV-000001").sheet_pending_fields == "order_number,payout,platform,sale_date,status"
    assert sheet.cell("INV-000001", "Status") == "Consigned"

    second = run(repository, sheet, [sale("02-AAA")])

    assert second.updated == [] and second.already_processed == ["02-AAA"]
    assert list(second.sheet_retry.written) == ["INV-000001"]
    assert sheet.cell("INV-000001", "Status") == "Sold"
    assert repository.get("INV-000001").sheet_pending_fields is None
    assert repository.get("INV-000002").status == "Consigned"


def test_a_unit_changed_during_the_sync_is_retried(repository, monkeypatch):
    add_unit(repository, 1, "Consigned")
    monkeypatch.setattr(repository, "apply_field_changes", lambda *args, **kwargs: ([], ["INV-000001"]))

    result = run(repository, sheet_from(repository), [sale("02-AAA")])

    assert result.updated == []
    assert result.unmatched[0]["reason"] == "INV-000001 changed during the sync; will retry"


def test_a_two_part_stockx_size_matches_the_unit_sizes_the_sheet_uses(repository):
    vest = add_unit(repository, 1, "Inventory", style="ZZ0017-910", size="2/3XL")

    result = run(repository, sheet_from(repository), [sale("04-AAA", inventory_type="STANDARD", style="ZZ0017-910", size="XXL/XXXL")])

    assert sold(result) == {"04-AAA": vest}


def test_a_missing_header_stops_the_sync_before_anything_is_saved(repository):
    add_unit(repository, 1, "Consigned")
    sheet = sheet_from(repository)
    sheet.rows[0] = [header for header in HEADERS if header != "Payout"]

    with pytest.raises(ValueError, match="Payout"):
        run(repository, sheet, [sale("02-AAA")])

    assert repository.get("INV-000001").status == "Consigned"


def test_an_order_with_an_unreadable_payout_is_reported(repository):
    add_unit(repository, 1, "Consigned")

    result = run(repository, sheet_from(repository), [sale("02-AAA", payout="n/a")])

    assert result.missing_data == [{"order_number": "02-AAA", "reason": "missing payout"}]
    assert repository.get("INV-000001").status == "Consigned"


def test_style_code_matching_checks_each_slash_delimited_code():
    combined = " ZZ0002-910 / ZZ0005-910 "

    assert split_sheet_style_codes(combined) == ("ZZ0002-910", "ZZ0005-910")
    assert sheet_style_matches(combined, "zz0002-910")
    assert sheet_style_matches(combined, "ZZ0005-910")
    assert not sheet_style_matches(combined, "ZZ0002-01")
    assert not sheet_style_matches(combined, "ZZ0037-910")


def test_style_codes_match_without_the_dash():
    assert sheet_style_matches("ZZ0013-938", "ZZ0013938")
    assert sheet_style_matches("ZZ0022-910", "ZZ0022910/ZZZZZ001-001")
    assert not sheet_style_matches("ZZ0013-938", "ZZ0013939")


def test_order_sheet_payload_extracts_fields_without_requiring_written_order_number():
    order = {
        "orderNumber": "02-SYN0000001",
        "createdAt": "2026-07-01T14:00:00.000Z",
        "inventoryType": "FLEX",
        "product": {"styleId": " zz0004-913 ", "productName": "Brand Basic Test"},
        "variant": {"variantValue": "M 10.0"},
        "payout": {"totalPayout": "83.25"},
    }

    payload = order_sheet_payload(order)

    assert payload == {
        "order_number": "02-SYN0000001",
        "style_code": "ZZ0004-913",
        "size": "10",
        "sale_date": "2026-07-01",
        "payout": 83.25,
        "platform": "StockX Flex",
        "product_name": "Brand Basic Test",
        "stockx_url": "https://stockx.com/search?s=ZZ0004-913",
    }


def test_stockx_platform_maps_standard_and_flex():
    assert stockx_platform("STANDARD", "123-456") == "StockX"
    assert stockx_platform("FLEX", "02-SYN0000001") == "StockX Flex"
    assert stockx_platform(None, "02-SYN0000001") == "StockX Flex"


def test_normalize_size_handles_common_stockx_size_formats():
    assert normalize_size("M 10.0") == "10"
    assert normalize_size("US 10.5") == "10.5"
    assert normalize_size("W 7.0") == "7W"
    assert normalize_size("7W") == "7W"


def test_normalize_sheet_date_handles_sheet_and_stockx_formats():
    assert normalize_sheet_date("2026-07-01") == "2026-07-01"
    assert normalize_sheet_date("07/01/2026") == "2026-07-01"


def test_stockx_search_url_uses_style_code():
    assert stockx_search_url(" zz0004-913 ") == "https://stockx.com/search?s=ZZ0004-913"
    assert stockx_search_url("") == ""


def test_order_needs_detail_only_when_required_list_fields_are_missing():
    complete_order = {
        "product": {"styleId": "ZZ0004-913"},
        "variant": {"variantValue": "10"},
        "payout": {"totalPayout": "83.25"},
    }

    assert order_needs_detail(complete_order) is False
    assert order_needs_detail({**complete_order, "payout": None}) is True
    assert order_needs_detail({**complete_order, "variant": {}}) is True


def test_iter_payout_ready_orders_reconciles_active_and_recent_history(monkeypatch):
    active_calls = []
    historical_calls = []
    detail_calls = []

    complete_pending = {
        "orderNumber": "pending-1",
        "product": {"styleId": "ZZ0004-913"},
        "variant": {"variantValue": "10"},
        "payout": {"totalPayout": "83.25"},
    }
    completed_needing_detail = {"orderNumber": "completed-1"}
    active_needing_detail = {"orderNumber": "active-detail-1"}
    active_detail = {
        "orderNumber": "active-detail-1",
        "createdAt": "2026-07-09T14:00:00.000Z",
        "product": {"styleId": "ZZ0040-903"},
        "variant": {"variantValue": "8"},
        "payout": {"totalPayout": "88"},
    }
    duplicate_history = {
        "orderNumber": "completed-1",
        "createdAt": "2026-07-08T14:00:00.000Z",
        "product": {"styleId": "ZZ0009-906"},
        "variant": {"variantValue": "9.5"},
        "payout": {"totalPayout": "102.25"},
    }
    new_history = {
        "orderNumber": "history-1",
        "product": {"styleId": "ZZ0018-930"},
        "variant": {"variantValue": "11"},
        "payout": {"totalPayout": "140"},
    }

    def fake_list_active_orders(order_status, page_size=100):
        active_calls.append((order_status, page_size))
        if order_status == "PAYOUTPENDING":
            return [complete_pending]
        if order_status == "PAYOUTCOMPLETED":
            return [completed_needing_detail, active_needing_detail]
        return []

    def fake_list_historical_orders(order_status, from_date, to_date, page_size=100):
        historical_calls.append((order_status, from_date, to_date, page_size))
        return [duplicate_history, new_history]

    def fake_get_order(order_number):
        detail_calls.append(order_number)
        if order_number == "active-detail-1":
            return active_detail
        return None

    monkeypatch.setattr(
        "services.stockx_order_sheet_sync.list_active_orders",
        fake_list_active_orders,
    )
    monkeypatch.setattr(
        "services.stockx_order_sheet_sync.list_historical_orders",
        fake_list_historical_orders,
    )
    monkeypatch.setattr("services.stockx_order_sheet_sync.get_order", fake_get_order)
    monkeypatch.setattr(
        "services.stockx_order_sheet_sync.history_lookback_dates",
        lambda days: ("2026-06-25", "2026-07-09"),
    )

    orders = list(iter_payout_ready_orders(history_lookback_days=14))

    assert [call[0] for call in active_calls] == list(ACTIVE_PAYOUT_READY_STATUSES)
    assert historical_calls == [(HISTORICAL_COMPLETED_STATUS, "2026-06-25", "2026-07-09", 100)]
    assert detail_calls == ["active-detail-1"]
    assert [order["orderNumber"] for order in orders] == [
        "pending-1",
        "completed-1",
        "active-detail-1",
        "history-1",
    ]


def test_history_lookback_dates_returns_bounded_window():
    from_date, to_date = history_lookback_dates(14)

    assert len(from_date) == 10
    assert len(to_date) == 10
    assert from_date <= to_date


@pytest.mark.parametrize("response", [{}, listing_status(""), listing_status("PENDING_REVIEW")])
def test_a_blank_or_unknown_listing_status_holds_the_sale_and_retries(repository, response):
    add_unit(repository, 1, "Consigned", listing_id="L-1")
    add_unit(repository, 2, "Consigned")
    reader = FakeReader({"L-1": response})

    result = run(repository, sheet_from(repository), [sale("02-AAA")], reader)

    assert result.updated == []
    assert "does not recognize; will retry" in result.unmatched[0]["reason"]
    assert repository.get("INV-000001").status == "Consigned"
    assert repository.get("INV-000002").status == "Consigned"


@pytest.mark.parametrize("status", ["INACTIVE", "DELETED", "CANCELED"])
def test_only_an_explicitly_inactive_listing_frees_its_unit(repository, status):
    add_unit(repository, 1, "Consigned", listing_id="L-1")
    reader = FakeReader({"L-1": listing_status(status)})

    result = run(repository, sheet_from(repository), [sale("02-AAA")], reader)

    assert sold(result) == {"02-AAA": "INV-000001"}


def test_a_unit_on_identity_hold_never_receives_a_sale(repository):
    from services.inventory_repository import FieldChange

    held = add_unit(repository, 1, "Consigned")
    repository.apply_field_changes({held: [FieldChange("identity_hold", None, "on another shoe's row")]}, source="test")

    result = run(repository, sheet_from(repository), [sale("02-AAA")], FakeReader({}))

    assert result.updated == [] and repository.get(held).status == "Consigned"
