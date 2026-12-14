"""Sync payout-ready StockX orders into the inventory database and Sheet.

The database is the source of truth. A new sale is matched to a unit by ID,
never by Sheet row: the unit whose saved listing sold with this order (each
candidate's listing is read directly), else the earliest-purchased unit of that
style and size that holds no other live listing, preferring the status the
order type implies (Flex: Consigned, Standard: Inventory). The sale is saved in
one transaction (unit fields, audit rows, processed order, pending Sheet
fields); the Sheet is then written by inventory ID. A Sheet write that fails
stays pending and is retried first on the next run. Anything uncertain is
reported and retried on the next poll.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from itertools import islice
import json
import os
from pathlib import Path
import re
from typing import Iterable
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from services.inventory_repository import (
    FieldChange,
    InventoryRepository,
    InventoryUnit,
    SOLD_STATUS,
    to_money,
)
from services.inventory_service import parse_sheet_date
from services.processed_order_repository import ProcessedOrderRepository
from services.sheet_unit_writer import SheetWriteResult, flush_pending
from services.sheets import resolve_sheet_columns, sheet_header_values
from services.stockx import BASE_URL, get_headers, print_stockx_error, stockx_get, to_float
from services.stockx_selling import FREE_LISTING_STATUSES, StockxReadError, StockxSellingReader
from services.inventory_jobs import one_at_a_time
from utils.performance import timed

ROOT_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT_DIR / ".env"
DEFAULT_WORKSHEET_NAME = "Sales"
DEFAULT_PAGE_SIZE = 100
ACTIVE_PAYOUT_READY_STATUSES = ("PAYOUTPENDING", "PAYOUTCOMPLETED")
HISTORICAL_COMPLETED_STATUS = "COMPLETED"
DEFAULT_HISTORY_LOOKBACK_DAYS = 14
SYNC_SOURCE = "stockx_sync"
# Sale dates are recorded in the business's local time, not UTC.
LOCAL_TIME_ZONE = ZoneInfo("America/Toronto")
# Listing reads per sync run (each candidate unit's saved listing).
SYNC_LISTING_BUDGET = 100
SOLD_LISTING_STATUSES = {"MATCHED", "COMPLETED"}
ACTIVE_LISTING_STATUS = "ACTIVE"
# Statuses that can receive a sale, best first, by the order's inventory type.
# Flex stock sits at StockX (Consigned); Standard ships from home (Inventory).
SALE_STATUS_PREFERENCE = {
    "FLEX": ("consigned", "pending", "inventory"),
    "STANDARD": ("inventory", "pending", "consigned"),
}
MATCHED_BY_LISTING = "listing ID"
MATCHED_BY_STYLE_SIZE = "style and size"
SALE_SHEET_REQUIRED_FIELDS = ("inventory_id", "sale_date", "status", "platform", "payout")

load_dotenv(ENV_PATH)


@dataclass
class StockxOrderSheetUpdate:
    order_number: str
    inventory_id: str
    style_code: str
    size: str
    sale_date: str
    payout: Decimal | str
    platform: str
    profit: Decimal | str = ""
    product_name: str = ""
    stockx_url: str = ""
    status: str = SOLD_STATUS
    matched_by: str = ""
    # Set when the unit's status did not match the order type (e.g. "was Pending").
    status_note: str = ""
    # False when the Sheet write failed; it is retried on the next run.
    sheet_written: bool = True


@dataclass
class SaleMatch:
    unit: InventoryUnit | None
    matched_by: str = ""
    status_note: str = ""
    reason: str = ""


@dataclass
class StockxOrderSyncResult:
    updated: list[StockxOrderSheetUpdate] = field(default_factory=list)
    already_processed: list[str] = field(default_factory=list)
    missing_data: list[dict] = field(default_factory=list)
    unmatched: list[dict] = field(default_factory=list)
    # Earlier Sheet writes retried at the start of this run.
    sheet_retry: SheetWriteResult | None = None

    def as_dict(self) -> dict:
        return {
            "updated": [update.__dict__ for update in self.updated],
            "already_processed": self.already_processed,
            "missing_data": self.missing_data,
            "unmatched": self.unmatched,
        }


@timed("stockx_order_sync")
@one_at_a_time("the StockX sold-item sync")
def sync_stockx_payout_ready_orders(
    sheet=None,
    orders: Iterable[dict] | None = None,
    worksheet_name: str | None = None,
    history_lookback_days: int = DEFAULT_HISTORY_LOOKBACK_DAYS,
    inventory_repository: InventoryRepository | None = None,
    processed_order_repository: ProcessedOrderRepository | None = None,
    database_path: str | Path | None = None,
    listing_reader: StockxSellingReader | None = None,
) -> StockxOrderSyncResult:
    if sheet is None:
        sheet = get_inventory_sheet(worksheet_name=worksheet_name)
    repository = inventory_repository or InventoryRepository(database_path)
    order_repository = processed_order_repository or ProcessedOrderRepository(database_path)
    reader = listing_reader or StockxSellingReader(max_requests=SYNC_LISTING_BUDGET)

    # A missing header stops the sync before anything is saved.
    resolve_sheet_columns(sheet_header_values(sheet), required=SALE_SHEET_REQUIRED_FIELDS)
    if orders is None:
        orders = iter_payout_ready_orders(history_lookback_days=history_lookback_days)

    result = StockxOrderSyncResult(sheet_retry=flush_pending(sheet, repository))
    units = None

    for order, recorded_orders in orders_with_recorded_numbers(orders, repository, order_repository):
        payload = order_sheet_payload(order)
        order_number = payload.get("order_number")
        if not order_number:
            result.missing_data.append({"reason": "missing orderNumber", "order": order})
            continue
        payout = order_payout(order)
        missing_fields = [
            field_name
            for field_name in ("style_code", "size", "sale_date")
            if is_blank(payload.get(field_name))
        ] + ([] if payout is not None else ["payout"])
        if missing_fields:
            result.missing_data.append(
                {"order_number": order_number, "reason": f"missing {', '.join(missing_fields)}"}
            )
            continue
        if order_number in recorded_orders:
            result.already_processed.append(order_number)
            continue

        if units is None:
            units = {unit.inventory_id: unit for unit in repository.list_units_without_order()}
        match = choose_sale_unit(order, payload, units, reader)
        if match.unit is None:
            result.unmatched.append(
                {
                    "order_number": order_number,
                    "style_code": payload["style_code"],
                    "size": payload["size"],
                    "reason": match.reason,
                }
            )
            continue

        unit = match.unit
        changes = order_sale_changes(unit, payload, payout)
        applied, _ = repository.apply_field_changes(
            {unit.inventory_id: changes},
            source=SYNC_SOURCE,
            mark_sheet_pending=True,
            processed_order=order_number,
        )
        if unit.inventory_id not in applied:
            result.unmatched.append(
                {
                    "order_number": order_number,
                    "style_code": payload["style_code"],
                    "size": payload["size"],
                    "reason": f"{unit.inventory_id} changed during the sync; will retry",
                }
            )
            continue
        del units[unit.inventory_id]
        recorded_orders.add(order_number)
        written = flush_pending(sheet, repository, [unit.inventory_id])
        result.updated.append(
            StockxOrderSheetUpdate(
                order_number=order_number,
                inventory_id=unit.inventory_id,
                style_code=payload["style_code"],
                size=payload["size"],
                sale_date=payload["sale_date"],
                payout=payout,
                platform=payload["platform"],
                profit=payout - unit.total_cost,
                product_name=payload["product_name"],
                stockx_url=payload["stockx_url"],
                matched_by=match.matched_by,
                status_note=match.status_note,
                sheet_written=unit.inventory_id in written.written,
            )
        )

    return result


def order_sale_changes(unit, payload, payout):
    values = {"status": SOLD_STATUS, "sale_date": storage_sale_date(payload["sale_date"]),
              "payout": payout, "platform": payload["platform"], "order_number": payload["order_number"]}
    return [FieldChange(name, getattr(unit, name), value)
            for name, value in values.items() if getattr(unit, name) != value]


def orders_with_recorded_numbers(orders, repository, order_repository):
    """Check both order indexes in bounded batches. The caller adds new sales
    to the batch's set immediately so duplicates cannot claim a second unit."""
    iterator = iter(orders)
    while batch := list(islice(iterator, DEFAULT_PAGE_SIZE)):
        numbers = {clean_text(order.get("orderNumber")) for order in batch}
        recorded = repository.recorded_orders(numbers)
        if remaining := numbers - recorded:
            recorded.update(order_repository.list_order_numbers(remaining))
        for order in batch:
            yield order, recorded


def choose_sale_unit(order: dict, payload: dict, units: dict[str, InventoryUnit], reader) -> SaleMatch:
    """The unit this sale belongs to, or why it cannot be decided yet."""

    order_number = payload["order_number"]
    style_code = payload["style_code"]
    preference = SALE_STATUS_PREFERENCE.get(
        clean_text(order.get("inventoryType")).upper(), SALE_STATUS_PREFERENCE["FLEX"]
    )
    candidates = sorted(
        (
            unit
            for unit in units.values()
            if not unit.order_number
            and not unit.identity_hold
            and unit.status.strip().lower() in preference
            and sheet_style_matches(unit.style_code, style_code)
            and sizes_match(unit.size, payload["size"])
        ),
        key=lambda unit: unit.inventory_id,
    )
    if not candidates:
        return SaleMatch(None, reason="no Inventory, Consigned or Pending unit of this style and size")

    free: list[InventoryUnit] = []
    sold_without_number: list[InventoryUnit] = []
    for unit in candidates:
        if not unit.stockx_listing_id:
            free.append(unit)
            continue
        try:
            listing = reader.listing(unit.stockx_listing_id)
        except StockxReadError as exc:
            return SaleMatch(None, reason=f"could not read {unit.inventory_id}'s listing ({exc}); will retry")
        status = clean_text(listing.get("status")).upper()
        sold_order = listing.get("order") if isinstance(listing.get("order"), dict) else {}
        sold_number = clean_text(sold_order.get("orderNumber") or listing.get("orderNumber"))
        if status in SOLD_LISTING_STATUSES:
            if sold_number == order_number:
                return SaleMatch(unit, MATCHED_BY_LISTING)
            if not sold_number:
                sold_without_number.append(unit)
            # Sold with another order: that sale is not synced yet.
            continue
        if status in FREE_LISTING_STATUSES:
            free.append(unit)  # the listing is gone, so the unit is free again
        elif status != ACTIVE_LISTING_STATUS:
            return SaleMatch(
                None,
                reason=f"{unit.inventory_id}'s listing has status {status or 'blank'}, which the bot "
                "does not recognize; will retry",
            )

    if sold_without_number:
        if len(sold_without_number) == 1:
            return SaleMatch(sold_without_number[0], MATCHED_BY_LISTING)
        return SaleMatch(None, reason="several of these listings sold; cannot tell which; will retry")
    if not free:
        return SaleMatch(None, reason="every unit of this style and size holds a different live listing")

    def rank(unit: InventoryUnit):
        purchased = parse_sheet_date(unit.purchase_date) or date.max
        return (preference.index(unit.status.strip().lower()), purchased, unit.inventory_id)

    unit = min(free, key=rank)
    note = "" if unit.status.strip().lower() == preference[0] else f"was {unit.status}; check Status"
    return SaleMatch(unit, MATCHED_BY_STYLE_SIZE, status_note=note)


def storage_sale_date(iso_date: str) -> str:
    return datetime.strptime(iso_date, "%Y-%m-%d").strftime("%m/%d/%Y")


def order_payout(order: dict) -> Decimal | None:
    """The order's total payout in exact cents, or None when missing or unreadable."""

    value = clean_text((order.get("payout") or {}).get("totalPayout"))
    try:
        return to_money(value) if value else None
    except (ArithmeticError, ValueError):
        return None


def iter_payout_ready_orders(
    history_lookback_days: int = DEFAULT_HISTORY_LOOKBACK_DAYS,
) -> Iterable[dict]:
    """Yield payout-ready orders from active status and recent history.

    StockX does not document a completion-time sort. This bounded reconciliation
    catches orders that pass through PAYOUTPENDING between sync runs while
    avoiding an unbounded historical scan.
    """

    candidates = {}

    for status in ACTIVE_PAYOUT_READY_STATUSES:
        for order in list_active_orders(order_status=status):
            add_order_candidate(candidates, order)

    from_date, to_date = history_lookback_dates(history_lookback_days)
    for order in list_historical_orders(
        order_status=HISTORICAL_COMPLETED_STATUS,
        from_date=from_date,
        to_date=to_date,
    ):
        add_order_candidate(candidates, order)

    for order in candidates.values():
        yield order_with_required_details(order)


def add_order_candidate(candidates: dict[str, dict], order: dict) -> None:
    order_number = clean_text(order.get("orderNumber"))
    if not order_number:
        return

    existing = candidates.get(order_number)
    if existing is None or required_order_field_score(order) > required_order_field_score(existing):
        candidates[order_number] = order


def required_order_field_score(order: dict) -> int:
    product = order.get("product") or {}
    variant = order.get("variant") or {}
    payout = order.get("payout") or {}
    values = (
        order.get("createdAt"),
        product.get("styleId"),
        variant.get("variantValue"),
        payout.get("totalPayout"),
    )
    return sum(not is_blank(value) for value in values)


def order_with_required_details(order: dict) -> dict:
    if not order_needs_detail(order):
        return order

    order_number = clean_text(order.get("orderNumber"))
    if not order_number:
        return order

    return get_order(order_number) or order


def order_needs_detail(order: dict) -> bool:
    product = order.get("product") or {}
    variant = order.get("variant") or {}
    payout = order.get("payout") or {}

    return (
        is_blank(payout.get("totalPayout"))
        or is_blank(product.get("styleId"))
        or is_blank(variant.get("variantValue"))
    )


def list_active_orders(
    order_status: str,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> list[dict]:
    orders = []
    page_number = 1

    while True:
        response = stockx_get(
            f"{BASE_URL}/selling/orders/active",
            headers=get_headers(),
            params={
                "orderStatus": order_status,
                "pageNumber": page_number,
                "pageSize": page_size,
            },
        )
        if response.status_code != 200:
            print_stockx_error("Error fetching StockX active orders", response)
            return orders

        data = response.json()
        orders.extend(data.get("orders", []))

        if not data.get("hasNextPage"):
            return orders
        page_number += 1


def list_historical_orders(
    order_status: str = HISTORICAL_COMPLETED_STATUS,
    from_date: str | None = None,
    to_date: str | None = None,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> list[dict]:
    orders = []
    page_number = 1

    params = {
        "orderStatus": order_status,
        "pageSize": page_size,
    }
    if from_date:
        params["fromDate"] = from_date
    if to_date:
        params["toDate"] = to_date

    while True:
        params["pageNumber"] = page_number
        response = stockx_get(
            f"{BASE_URL}/selling/orders/history",
            headers=get_headers(),
            params=params,
        )
        if response.status_code != 200:
            print_stockx_error("Error fetching StockX historical orders", response)
            return orders

        data = response.json()
        orders.extend(data.get("orders", []))

        if not data.get("hasNextPage"):
            return orders
        page_number += 1


def get_order(order_number: str) -> dict | None:
    response = stockx_get(
        f"{BASE_URL}/selling/orders/{order_number}",
        headers=get_headers(),
    )
    if response.status_code == 200:
        return response.json()

    print_stockx_error(f"Error fetching StockX order {order_number}", response)
    return None


def get_inventory_sheet(worksheet_name: str | None = None):
    sheet_id = os.getenv("SHEET_ID")
    if not sheet_id:
        raise ValueError("SHEET_ID is missing from .env")

    from utils.sheets_api import get_sheet

    return get_sheet(sheet_id, worksheet_name or DEFAULT_WORKSHEET_NAME)


def order_sheet_payload(order: dict) -> dict:
    product = order.get("product") or {}
    return {
        **order_match_payload(order),
        "product_name": clean_text(product.get("productName")),
        "stockx_url": stockx_search_url(product.get("styleId")),
    }


def order_match_payload(order: dict) -> dict:
    """Matching and history fields, without constructing Discord display links."""
    product = order.get("product") or {}
    variant = order.get("variant") or {}
    payout = order.get("payout") or {}

    return {
        "order_number": clean_text(order.get("orderNumber")),
        "style_code": normalize_order_style_code(product.get("styleId")),
        "size": normalize_size(variant.get("variantValue")),
        "sale_date": format_stockx_sale_date(order.get("createdAt")),
        "platform": stockx_platform(order.get("inventoryType"), order.get("orderNumber")),
        "payout": format_payout(payout.get("totalPayout")),
    }


def stockx_platform(inventory_type: str | None, order_number: str | None = None) -> str:
    normalized_type = clean_text(inventory_type).upper()
    if normalized_type == "FLEX" or clean_text(order_number).upper().startswith("02-"):
        return "StockX Flex"
    if normalized_type == "DIRECT":
        # The Sheet calls StockX Direct sales "StockX DFS".
        return "StockX DFS"
    return "StockX"


def format_stockx_sale_date(value: str | None) -> str:
    text = clean_text(value)
    if not text:
        return ""

    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text

    if parsed.tzinfo:
        parsed = parsed.astimezone(LOCAL_TIME_ZONE)
    return parsed.date().isoformat()


def normalize_sheet_date(value) -> str:
    text = clean_text(value)
    day = parse_sheet_date(text)
    return day.isoformat() if day else text


def history_lookback_dates(days: int) -> tuple[str, str]:
    today = datetime.now(timezone.utc).date()
    start = today - timedelta(days=max(days, 0))
    return start.isoformat(), today.isoformat()


def format_payout(value):
    number = to_float(value)
    if number is None:
        return clean_text(value)
    return number


def stockx_search_url(style_code: str | None) -> str:
    normalized_style = normalize_order_style_code(style_code)
    if not normalized_style:
        return ""
    return f"https://stockx.com/search?s={quote_plus(normalized_style)}"


def normalize_order_style_code(value) -> str:
    return clean_text(value).upper()


def split_sheet_style_codes(value) -> tuple[str, ...]:
    """Return the individual normalized codes stored in a slash-delimited cell."""

    return tuple(
        normalized
        for part in clean_text(value).split("/")
        if (normalized := normalize_order_style_code(part))
    )


def undashed_style_code(code: str) -> str:
    return code.replace("-", "").replace(" ", "")


def sheet_style_matches(first, second) -> bool:
    """Match exact individual codes, including either side containing alternatives.
    Dashes and spaces are ignored: StockX writes some codes as ZZ0013938."""

    first_codes = {undashed_style_code(code) for code in split_sheet_style_codes(first)}
    second_codes = {undashed_style_code(code) for code in split_sheet_style_codes(second)}
    return bool(first_codes and second_codes and first_codes.intersection(second_codes))


def normalize_size(value) -> str:
    from utils.size_normalization import normalize_size as normalize
    return normalize(value)


# Normalized sizes that mean "one size"; a blank Sheet size counts as one.
ONE_SIZE_VALUES = {"", "N/A", "NA", "OS", "O/S", "OSFA", "ONESIZE", "1SIZE"}
# The Sheet writes 2XL and 3XL; StockX writes XXL and XXXL.
SIZE_ALIASES = {"XXL": "2XL", "XXXL": "3XL"}
# Sheet shorthand for a two-size item: "2/3XL" is 2XL/3XL.
XL_PAIR_SHORTHAND = re.compile(r"(\d)/(\d)XL")


def sizes_match(unit_size: str, stockx_size: str) -> bool:
    """One rule for every StockX-to-unit size comparison.

    Formats are normalized first (2XL = XXL). A two-part StockX size
    ("XL / Men's 12-13", "6W / 4.5M") matches a unit holding either half, or
    the same two halves ("2/3XL" = "XXL/XXXL"). A StockX size that is blank or
    one-size matches only a one-size unit.
    """

    unit, stockx = canonical_size(unit_size), canonical_size(stockx_size)
    if stockx in ONE_SIZE_VALUES:
        return unit in ONE_SIZE_VALUES
    if unit == stockx:
        return True
    stockx_halves, unit_halves = size_halves(stockx), size_halves(unit)
    if len(stockx_halves) < 2:
        return False
    if len(unit_halves) > 1:
        return set(unit_halves) == set(stockx_halves)
    return unit in stockx_halves


def size_halves(size: str) -> list[str]:
    shorthand = XL_PAIR_SHORTHAND.fullmatch(size)
    if shorthand:
        return [canonical_size(f"{half}XL") for half in shorthand.groups()]
    return [canonical_size(half) for half in size.split("/")]


def canonical_size(size: str) -> str:
    size = normalize_size(size)
    return SIZE_ALIASES.get(size, size)


def trim_decimal_zero(value: str) -> str:
    return re.sub(r"\.0($|[A-Z]+$)", r"\1", value)


def clean_text(value) -> str:
    if value is None:
        return ""
    return str(value).strip()


def is_blank(value) -> bool:
    return value is None or clean_text(value) == ""






def column_letter(column_number: int) -> str:
    if column_number < 1:
        raise ValueError("column_number must be 1 or greater")

    letters = []
    while column_number:
        column_number, remainder = divmod(column_number - 1, 26)
        letters.append(chr(65 + remainder))
    return "".join(reversed(letters))


def main() -> None:
    from utils.stockx_api import ensure_valid_token

    ensure_valid_token()
    result = sync_stockx_payout_ready_orders()
    print(json.dumps(result.as_dict(), indent=2, default=str))


if __name__ == "__main__":
    main()
