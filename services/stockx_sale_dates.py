"""Convert StockX sale dates to Toronto dates (``sale date correction``).

Older sales were recorded with the UTC date of the order, so a sale made in a
Toronto evening shows the next day. For every Sold unit linked to a StockX
order, the sale date becomes the Toronto date of the order's ``createdAt``.
Only a one-day difference is changed (the UTC shift); anything further off is
reported and left alone, as is any order StockX no longer returns. Changes are
saved in the database first, then written to the Sheet by inventory ID. A
preview writes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from services.inventory_repository import FieldChange, InventoryRepository, SOLD_STATUS
from services.inventory_service import parse_sheet_date, storage_date
from services.sheet_unit_writer import SheetWriteResult, flush_pending
from services.sheets import get_inventory_sheet
from services.stockx_history_link import (
    HISTORY_REQUEST_BUDGET,
    fetch_all_orders,
    history_start,
    utc_today,
)
from services.stockx_order_sheet_sync import clean_text, format_stockx_sale_date
from services.stockx_selling import StockxSellingReader
from services.inventory_jobs import one_at_a_time


SALE_DATE_SOURCE = "stockx_sale_dates"
# The only difference a time-zone conversion can explain.
MAX_SHIFT_DAYS = 1


@dataclass
class SaleDateResult:
    applied: bool = False
    orders_read: int = 0
    # {inventory_id, order_number, old, new}
    changes: list[dict] = field(default_factory=list)
    already_right: int = 0
    # Differences larger than the time-zone shift: reported, not changed.
    too_far: list[dict] = field(default_factory=list)
    missing_orders: list[dict] = field(default_factory=list)
    # Changes left out because the run was limited to other units.
    left_out: list[dict] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    sheet: SheetWriteResult | None = None
    requests_made: int = 0


@one_at_a_time("sale date correction")
def fix_sale_dates(
    *,
    apply: bool = False,
    reader: StockxSellingReader | None = None,
    sheet=None,
    repository: InventoryRepository | None = None,
    database_path: str | Path | None = None,
    today: date | None = None,
    only: set[str] | None = None,
) -> SaleDateResult:
    """``only``: change just these inventory IDs; other changes are reported in ``left_out``."""
    repository = repository or InventoryRepository(database_path)
    reader = reader or StockxSellingReader(max_requests=HISTORY_REQUEST_BUDGET)
    units = repository.list_units()
    orders = fetch_all_orders(reader, history_start(units), today or utc_today())

    result, changes_by_id = compute_sale_dates(units, orders)
    if only is not None:
        result.left_out = [entry for entry in result.changes if entry["inventory_id"] not in only]
        result.changes = [entry for entry in result.changes if entry["inventory_id"] in only]
        changes_by_id = {inventory_id: changes for inventory_id, changes in changes_by_id.items() if inventory_id in only}
    result.requests_made = reader.requests_made
    if apply:
        applied, conflicts = repository.apply_field_changes(
            changes_by_id, source=SALE_DATE_SOURCE, mark_sheet_pending=True
        )
        result.conflicts = sorted(conflicts)
        result.changes = [entry for entry in result.changes if entry["inventory_id"] in applied]
        result.applied = True
        result.sheet = flush_pending(sheet or get_inventory_sheet(), repository)
    return result


def compute_sale_dates(units, orders: list[dict]) -> tuple[SaleDateResult, dict[str, list[FieldChange]]]:
    """Decide the changes without reading or writing anything."""

    result = SaleDateResult(orders_read=len(orders))
    created = {clean_text(order.get("orderNumber")): order.get("createdAt") for order in orders}
    changes_by_id: dict[str, list[FieldChange]] = {}
    for unit in sorted(units, key=lambda unit: unit.inventory_id):
        if not unit.order_number or unit.status.strip().lower() != SOLD_STATUS.lower():
            continue
        entry = {"inventory_id": unit.inventory_id, "order_number": unit.order_number, "old": unit.sale_date}
        local = format_stockx_sale_date(created.get(unit.order_number))
        toronto = parse_sheet_date(local)
        if toronto is None:
            result.missing_orders.append(entry)
            continue
        new = storage_date(toronto)
        current = parse_sheet_date(unit.sale_date)
        if current == toronto:
            result.already_right += 1
            continue
        entry["new"] = new
        if current is not None and abs((current - toronto).days) > MAX_SHIFT_DAYS:
            result.too_far.append(entry)
            continue
        changes_by_id[unit.inventory_id] = [FieldChange("sale_date", unit.sale_date, new)]
        result.changes.append(entry)
    return result, changes_by_id
