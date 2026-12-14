from dataclasses import replace
from decimal import Decimal

import pytest

from mobile_app.direct_sale_preview import DirectSalePreview
from mobile_app.direct_sale_sheet import direct_sale_sheet_fields
from services.sheet_unit_writer import write_unit_fields
from tests.services.test_stockx_order_sheet_sync import COLUMN, FakeSheet, HEADERS


def reviewed_sale(*, net_received="120.55", sold_at="2026-07-02T02:30:00+00:00"):
    return DirectSalePreview(
        inventory_id="INV-000001", channel="direct", currency="CAD", sold_at=sold_at,
        item_price="150.00", total_cost="105.00", net_received=net_received,
        platform_fee=None, processing_fee=None, shipping_charged=None,
        postage_paid=None, sales_tax=None, profit="15.55" if net_received else None,
        holds=(), ready_for_confirmation=True,
    )


def test_existing_sales_columns_use_toronto_date_and_net_received_without_stockx_order():
    fields = direct_sale_sheet_fields(reviewed_sale())
    assert fields == {
        "status": "Sold", "sale_date": "07/01/2026",
        "platform": "Direct", "payout": Decimal("120.55"),
    }
    assert "order_number" not in fields
    assert "item_price" not in fields


def test_unknown_net_and_blocked_review_cannot_be_projected():
    with pytest.raises(ValueError, match="Net received is required"):
        direct_sale_sheet_fields(reviewed_sale(net_received=None))
    with pytest.raises(ValueError, match="clear direct-sale review"):
        direct_sale_sheet_fields(replace(reviewed_sale(), holds=("active_stockx_listing",), ready_for_confirmation=False))


def test_fake_sales_sheet_updates_only_the_matching_unit_and_existing_sale_columns():
    rows = [HEADERS]
    for inventory_id in ("INV-000002", "INV-000001"):
        row = [""] * len(HEADERS)
        row[COLUMN["Inventory ID"]] = inventory_id
        row[COLUMN["Status"]] = "Inventory"
        rows.append(row)
    sheet = FakeSheet(rows)
    before_other_unit = list(sheet.rows[1])
    result = write_unit_fields(sheet, {"INV-000001": direct_sale_sheet_fields(reviewed_sale())})
    assert list(result.written) == ["INV-000001"]
    assert sheet.rows[0] == HEADERS and sheet.rows[1] == before_other_unit
    assert [sheet.cell("INV-000001", name) for name in ("Status", "Sale Date", "Platform", "Payout", "Order Number")] == [
        "Sold", "07/01/2026", "Direct", "120.55", "",
    ]
