"""Link past StockX sales to inventory units (``sales history link``).

Each StockX order is matched to Sold Sheet rows on the values the sold-item
sync wrote for it: style code, size and platform exactly, sale date within a
day (UTC vs local time) and payout within a cent. Style codes compare without
dashes; 2XL equals XXL; a StockX size like "XL / Men's 12-13" matches either
half. When StockX has no style code the style is skipped; when it has no size
the row must be one-size.

Sales by Other rows (partner sales) compete in the same matching but are only
labelled, never linked; on apply their Order Number cell is filled. An order
number already in that column takes the order out of matching. Orders and rows
that match each other form a group. A group links only when it has as many
orders as rows and either every order matches every row (identical pairs pair
by sale date), exactly one pairing fits every match, or one pairing fits best
(smallest payout difference, then smallest date difference; marked for review).
Anything else is reported, never guessed. A dry run writes nothing.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from operator import itemgetter
from pathlib import Path

from services.inventory_repository import (
    FieldChange,
    InventoryRepository,
    InventoryUnit,
    SOLD_STATUS,
    is_valid_inventory_id,
)
from services.inventory_service import parse_sheet_money, sheet_value
from services.sheet_unit_writer import flush_pending
from services.sheets import (
    get_inventory_sheet,
    normalize_header,
    resolve_sheet_columns,
    write_column_cells,
)
from services.stockx_order_sheet_sync import (
    ACTIVE_PAYOUT_READY_STATUSES,
    HISTORICAL_COMPLETED_STATUS,
    clean_text,
    normalize_sheet_date,
    order_needs_detail,
    order_match_payload,
    sheet_style_matches,
    sizes_match,
)
from services.stockx_selling import StockxReadError, StockxSellingReader, parse_money
from services.inventory_jobs import one_at_a_time


LINK_SOURCE = "stockx_history"
HISTORY_WINDOW_DAYS = 30
HISTORY_REQUEST_BUDGET = 1000
# Sold listings; StockX moves a listing to MATCHED when it sells, then COMPLETED.
COMPLETED_LISTING_STATUSES = "MATCHED,COMPLETED"
DEFAULT_HISTORY_START = date(2024, 1, 1)
SALE_DATE_TOLERANCE_DAYS = 1
PAYOUT_TOLERANCE = Decimal("0.01")
# StockX leaves style or size blank (or "N/A") on sets, bags and towels.
UNKNOWN_STYLE_CODES = {"", "N/A", "NA"}
# Larger non-closed groups are reported instead of searched for a pairing.
PAIRING_MAX_GROUP = 8
# The sold-item sync writes "StockX DFS"; older code wrote "StockX Direct".
PLATFORM_ALIASES = {"stockx direct": "stockx dfs"}
SALES_BY_OTHER_WORKSHEET = "Sales by Other"
SALES_BY_OTHER_HEADERS = {
    "sale_date": "DOS",
    "platform": "Platform",
    "style_code": "Style Code",
    "size": "Size",
    "payout": "Payout",
}
SALES_BY_OTHER_ORDER_HEADER = "Order Number"
# Candidate key for a Sales by Other row; Sales candidates are inventory IDs.
OTHER_ROW_PREFIX = "Sales by Other row "
MATCH_REQUIRED_FIELDS = (
    "inventory_id",
    "status",
    "style_code",
    "size",
    "sale_date",
    "platform",
    "payout",
)


@dataclass
class HistoryLinkResult:
    applied: bool = False
    orders_read: int = 0
    linked: list[dict] = field(default_factory=list)
    already_linked: int = 0
    unmatched: list[dict] = field(default_factory=list)
    ambiguous: list[dict] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    sold_without_order: list[str] = field(default_factory=list)
    sheet_cells_written: int = 0
    sheet_columns_missing: list[str] = field(default_factory=list)
    sheet_error: str | None = None
    requests_made: int = 0
    listing_ids_from_orders: int = 0
    listing_ids_from_listings: int = 0
    listing_lookup_error: str | None = None
    sales_by_other: list[dict] = field(default_factory=list)
    sales_by_other_error: str | None = None
    already_in_sales_by_other: int = 0
    # (Sales by Other row, order number) pairs written on apply.
    other_order_numbers: list[tuple[int, str]] = field(default_factory=list)
    other_cells_written: int = 0
    other_rows_changed: list[int] = field(default_factory=list)
    other_sheet_error: str | None = None


@one_at_a_time("sales history link")
def link_stockx_history(
    *,
    apply: bool = False,
    reader: StockxSellingReader | None = None,
    sheet=None,
    repository: InventoryRepository | None = None,
    database_path: str | Path | None = None,
    today: date | None = None,
    other_sheet=None,
) -> HistoryLinkResult:
    repository = repository or InventoryRepository(database_path)
    reader = reader or StockxSellingReader(max_requests=HISTORY_REQUEST_BUDGET)
    resolved_sheet = sheet or get_inventory_sheet()
    units = {unit.inventory_id: unit for unit in repository.list_units()}

    orders = fetch_all_orders(
        reader, history_start(units.values()), today or utc_today(),
        already_linked={unit.order_number for unit in units.values() if unit.order_number},
    )
    rows = resolved_sheet.get_all_values()
    other_rows, other_error = None, None
    try:
        if other_sheet is None and sheet is None:
            other_sheet = resolved_sheet.spreadsheet.worksheet(SALES_BY_OTHER_WORKSHEET)
        if other_sheet is not None:
            other_rows = other_sheet.get_all_values()
    except Exception as exc:
        # Read-only extra: it only labels orders; linking works without it.
        other_error = f"could not read {SALES_BY_OTHER_WORKSHEET}: {exc}"
    result, changes_by_id = compute_history_links(orders, rows, units, other_rows)
    result.sales_by_other_error = result.sales_by_other_error or other_error
    if units_missing_listing_ids(units, changes_by_id):
        try:
            completed = reader.listing_items(COMPLETED_LISTING_STATUSES)
        except StockxReadError as exc:
            # Listing IDs are a bonus: order links are saved even if this read fails.
            result.listing_lookup_error = str(exc)
        else:
            result.listing_ids_from_listings = add_listing_ids_from_listings(
                completed, units, changes_by_id
            )
    result.requests_made = reader.requests_made

    if apply:
        applied, conflicts = repository.apply_field_changes(
            changes_by_id, source=LINK_SOURCE, mark_sheet_pending=True
        )
        result.conflicts.extend({"inventory_id": inventory_id} for inventory_id in conflicts)
        result.linked = [entry for entry in result.linked if entry["inventory_id"] in applied]
        result.applied = True
        # Written by inventory ID from a fresh read; anything not written stays
        # pending in the database and is retried by the next sync.
        written = flush_pending(resolved_sheet, repository)
        result.sheet_cells_written = written.cells_written
        result.sheet_columns_missing = list(written.missing_columns)
        result.sheet_error = written.error
        if result.other_order_numbers and other_sheet is not None:
            try:
                written, changed, missing = sync_other_order_numbers(
                    other_sheet, other_rows, result.other_order_numbers
                )
            except Exception as exc:
                result.other_sheet_error = str(exc)
            else:
                result.other_cells_written, result.other_rows_changed = written, changed
                result.sheet_columns_missing.extend(missing)
    return result


def fetch_all_orders(
    reader: StockxSellingReader, start: date, end: date, *, already_linked: set[str] | None = None
) -> list[dict]:
    """Every completed and payout-ready order, de-duplicated by order number.

    History is read in 30-day windows so no single request depends on how wide
    a date range StockX accepts. Orders missing a matching field get a detail
    read unless the caller only needs to count an existing link. Any failed
    read raises and the whole run stops.
    """

    orders: dict[str, dict] = {}
    window_start = start
    while window_start <= end:
        window_end = min(window_start + timedelta(days=HISTORY_WINDOW_DAYS - 1), end)
        for order in reader.orders(
            "/selling/orders/history",
            {
                "orderStatus": HISTORICAL_COMPLETED_STATUS,
                "fromDate": window_start.isoformat(),
                "toDate": window_end.isoformat(),
            },
        ):
            keep_order(orders, order)
        window_start = window_end + timedelta(days=1)

    for status in ACTIVE_PAYOUT_READY_STATUSES:
        for order in reader.orders("/selling/orders/active", {"orderStatus": status}):
            keep_order(orders, order)

    for number, order in orders.items():
        if (not already_linked or number not in already_linked) and order_needs_detail(order):
            orders[number] = reader.order(number)
    return list(orders.values())


def keep_order(orders: dict[str, dict], order: dict) -> None:
    number = str(order.get("orderNumber") or "").strip()
    if number and number not in orders:
        orders[number] = order


def compute_history_links(
    orders: list[dict],
    rows: list[list],
    units: dict[str, InventoryUnit],
    other_rows: list[list] | None = None,
) -> tuple[HistoryLinkResult, dict[str, list[FieldChange]]]:
    columns = resolve_sheet_columns(rows[0] if rows else [], required=MATCH_REQUIRED_FIELDS)
    result = HistoryLinkResult(orders_read=len(orders))
    linked_orders = {unit.order_number for unit in units.values() if unit.order_number}

    # Candidates: unlinked Sold units in Sales, keyed by inventory ID, and Sales
    # by Other rows without an order number, keyed by row (labelled, not linked).
    candidates: dict[str, tuple[list, dict]] = {}
    sales_rows: dict[str, int] = {}
    for row_number, row in enumerate(rows[1:], start=2):
        inventory_id = sheet_value(row, columns["inventory_id"]).upper()
        # A unit already linked to an order is no longer a candidate for another.
        if (
            is_valid_inventory_id(inventory_id)
            and inventory_id in units
            and not units[inventory_id].order_number
            and sheet_value(row, columns["status"]).lower() == SOLD_STATUS.lower()
        ):
            candidates[inventory_id] = (row, columns)
            sales_rows[inventory_id] = row_number
    recorded_elsewhere: set[str] = set()
    if other_rows:
        try:
            other_columns = sales_by_other_columns(other_rows[0])
        except ValueError as exc:
            result.sales_by_other_error = str(exc)
        else:
            for row_number, row in enumerate(other_rows[1:], start=2):
                recorded = other_order_number(row, other_columns)
                if recorded:
                    recorded_elsewhere.add(recorded)
                else:
                    candidates[f"{OTHER_ROW_PREFIX}{row_number}"] = (row, other_columns)

    # Index exact Sheet values, including fractional cents. Only the range
    # within the inclusive payout tolerance can contain a match.
    by_payout = []
    for key, (row, row_columns) in candidates.items():
        try:
            amount = parse_sheet_money(sheet_value(row, row_columns["payout"]))
        except ValueError:
            continue
        if amount is not None:
            by_payout.append((amount, key))
    by_payout.sort()
    candidates_by_order: dict[str, set[str]] = {}
    payloads: dict[str, dict] = {}
    payouts: dict[str, Decimal] = {}
    orders_by_number = {}
    for order in orders:
        number = clean_text(order.get("orderNumber"))
        if not number:
            continue
        if number in linked_orders:
            result.already_linked += 1
            continue
        if number.upper() in recorded_elsewhere:
            result.already_in_sales_by_other += 1
            continue
        orders_by_number[number] = order
        payload = order_match_payload(order)
        payloads[number] = payload
        payout = parse_money(payload["payout"])
        missing = ["sale_date"] if not payload["sale_date"] else []
        if payout is None:
            missing.append("payout")
        if missing:
            result.unmatched.append(
                {"order_number": number, "reason": f"order is missing {', '.join(missing)}"}
            )
            continue
        payouts[number] = payout
        start = bisect_left(by_payout, payout - PAYOUT_TOLERANCE, key=itemgetter(0))
        end = bisect_right(by_payout, payout + PAYOUT_TOLERANCE, key=itemgetter(0))
        candidates_by_order[number] = {
            key
            for _, key in by_payout[start:end]
            if row_matches_order(*candidates[key], payload, payout)
        }

    del by_payout
    orders_by_unit: dict[str, set[str]] = {}
    for number, matches in candidates_by_order.items():
        for key in matches:
            orders_by_unit.setdefault(key, set()).add(number)

    def candidate_date(key: str) -> str:
        row, row_columns = candidates[key]
        return normalize_sheet_date(sheet_value(row, row_columns["sale_date"]))

    def fit(order: str, key: str) -> tuple[Decimal, int]:
        """How far a matching row is from an order: payout difference, then days."""
        row, row_columns = candidates[key]
        row_payout = parse_sheet_money(sheet_value(row, row_columns["payout"]))
        order_date = date.fromisoformat(payloads[order]["sale_date"])
        days = abs((date.fromisoformat(candidate_date(key)) - order_date).days)
        return abs(row_payout - payouts[order]), days

    changes_by_id: dict[str, list[FieldChange]] = {}
    grouped: set[str] = set()
    for number, matches in candidates_by_order.items():
        if not matches:
            result.unmatched.append({**payloads.pop(number), "reason": "no Sold row matches"})
            continue
        if number in grouped:
            continue
        group_orders, group_units = connected_group(number, candidates_by_order, orders_by_unit)
        grouped |= group_orders
        # A closed group (as many orders as rows, every order matching every
        # row) pairs identical sales by sale date, then key; never by row.
        # Otherwise one pairing must fit every match, or fit best.
        closed = len(group_orders) == len(group_units) and all(
            candidates_by_order[order] == group_units for order in group_orders
        )
        if closed and len(group_orders) == 1:
            pairs = [(number, next(iter(matches)))]
            how = None
        elif closed:
            ordered_orders = sorted(group_orders, key=lambda order: (payloads[order]["sale_date"], order))
            ordered_units = sorted(group_units, key=lambda key: (candidate_date(key), key))
            pairs = list(zip(ordered_orders, ordered_units))
            how = "date"
        else:
            pairs, how = choose_pairing(group_orders, group_units, candidates_by_order, fit)
        if pairs is None:
            for order in sorted(group_orders):
                result.ambiguous.append(
                    {
                        **payloads.pop(order),
                        "inventory_ids": sorted(candidates_by_order[order]),
                        "other_orders": sorted(
                            {
                                other
                                for key in candidates_by_order[order]
                                for other in orders_by_unit[key]
                                if other != order
                            }
                        ),
                    }
                )
            continue

        for order, key in pairs:
            if key.startswith(OTHER_ROW_PREFIX):
                row_number = int(key[len(OTHER_ROW_PREFIX):])
                result.sales_by_other.append(
                    {**payloads.pop(order), "sales_by_other_row": row_number, "match": how}
                )
                result.other_order_numbers.append((row_number, order))
                continue
            unit = units[key]
            changes = [FieldChange("order_number", None, order)]
            listing_id = str(orders_by_number[order].get("listingId") or "").strip()
            if listing_id and not unit.stockx_listing_id:
                changes.append(FieldChange("stockx_listing_id", None, listing_id))
                result.listing_ids_from_orders += 1
            changes_by_id[key] = changes
            result.linked.append(
                {
                    **payloads.pop(order),
                    "inventory_id": key,
                    "row": sales_rows[key],
                    "paired": how == "date",
                    "match": how,
                }
            )

    result.sold_without_order = sorted(
        unit.inventory_id
        for unit in units.values()
        if unit.status.lower() == SOLD_STATUS.lower()
        and not unit.order_number
        and unit.inventory_id not in changes_by_id
    )
    return result, changes_by_id


def connected_group(
    start: str,
    candidates_by_order: dict[str, set[str]],
    orders_by_unit: dict[str, set[str]],
) -> tuple[set[str], set[str]]:
    """Every order and unit linked to ``start`` through shared candidates."""

    orders, units = {start}, set()
    pending = [start]
    while pending:
        for inventory_id in candidates_by_order[pending.pop()]:
            if inventory_id in units:
                continue
            units.add(inventory_id)
            for other in orders_by_unit[inventory_id]:
                if other not in orders:
                    orders.add(other)
                    pending.append(other)
    return orders, units


def choose_pairing(
    group_orders: set[str],
    group_units: set[str],
    candidates_by_order: dict[str, set[str]],
    fit,
) -> tuple[list[tuple[str, str]] | None, str | None]:
    """Pair every order with its own matching row. Returns the pairs and how
    they were chosen: "only" (one pairing fits every match) or "closest" (one
    pairing has the smallest total payout difference, then date difference).
    None when there is no pairing, or no single best one."""

    if len(group_orders) != len(group_units) or len(group_orders) > PAIRING_MAX_GROUP:
        return None, None
    orders = sorted(group_orders, key=lambda order: (len(candidates_by_order[order]), order))
    # Prefixes using the same units have identical remaining choices. Retain
    # the best score, its unique path (None for a tie), and the count of all
    # feasible paths so "only" and "closest" stay distinct. At most 2**8
    # subsets across all stages, instead of materializing up to 8! pairings.
    states = {frozenset(): ((Decimal(0), 0), [], 1)}
    for order in orders:
        fits = {key: fit(order, key) for key in candidates_by_order[order]}
        following = {}
        for used, ((amount, days), path, count) in states.items():
            for key, (delta, distance) in fits.items():
                if key in used:
                    continue
                target = used | {key}
                score = (amount + delta, days + distance)
                best, best_path, total = following.get(target, (None, None, 0))
                if best is None or score < best:
                    best = score
                    best_path = None if path is None else path + [(order, key)]
                elif score == best:
                    best_path = None
                following[target] = best, best_path, total + count
        states = following
    _, pairs, count = states.get(frozenset(group_units), (None, None, 0))
    if pairs is None:
        return None, None
    return pairs, "only" if count == 1 else "closest"


def units_missing_listing_ids(
    units: dict[str, InventoryUnit],
    changes_by_id: dict[str, list[FieldChange]],
) -> dict[str, str]:
    """Order number -> inventory ID for linked units that still have no listing ID."""

    missing = {}
    for inventory_id, unit in units.items():
        pending = {change.field: change.new_value for change in changes_by_id.get(inventory_id, [])}
        order_number = pending.get("order_number") or unit.order_number
        listing_id = pending.get("stockx_listing_id") or unit.stockx_listing_id
        if order_number and not listing_id:
            missing[order_number] = inventory_id
    return missing


def add_listing_ids_from_listings(
    listings: list[dict],
    units: dict[str, InventoryUnit],
    changes_by_id: dict[str, list[FieldChange]],
) -> int:
    """Match sold listings to units by order number only. Returns IDs added."""

    missing = units_missing_listing_ids(units, changes_by_id)
    taken = {unit.stockx_listing_id for unit in units.values() if unit.stockx_listing_id}
    taken |= {
        change.new_value
        for changes in changes_by_id.values()
        for change in changes
        if change.field == "stockx_listing_id"
    }
    by_order: dict[str, set[str]] = {}
    for item in listings:
        order = item.get("order") if isinstance(item.get("order"), dict) else {}
        number = str(order.get("orderNumber") or item.get("orderNumber") or "").strip()
        listing_id = str(item.get("listingId") or "").strip()
        if number and listing_id:
            by_order.setdefault(number, set()).add(listing_id)

    added = 0
    for number, inventory_id in missing.items():
        listing_ids = by_order.get(number, set())
        # Exactly one listing for the order, and not already on another unit.
        if len(listing_ids) != 1:
            continue
        (listing_id,) = listing_ids
        if listing_id in taken:
            continue
        changes_by_id.setdefault(inventory_id, []).append(
            FieldChange("stockx_listing_id", None, listing_id)
        )
        taken.add(listing_id)
        added += 1
    return added


def row_matches_order(row: list, columns: dict[str, int], payload: dict, payout: Decimal) -> bool:
    """Style code, size and platform must match exactly. The sale date may be one
    day off (StockX dates are UTC; the Sheet uses local time) and the payout one
    cent off (rounding). A style StockX does not give is skipped; a size it does
    not give must be one-size on the Sheet."""

    try:
        row_payout = parse_sheet_money(sheet_value(row, columns["payout"]))
    except ValueError:
        return False
    return (
        row_payout is not None
        and abs(row_payout - payout) <= PAYOUT_TOLERANCE
        and styles_match(sheet_value(row, columns["style_code"]), payload["style_code"])
        and sizes_match(sheet_value(row, columns["size"]), payload["size"])
        and dates_within_a_day(sheet_value(row, columns["sale_date"]), payload["sale_date"])
        and canonical_platform(sheet_value(row, columns["platform"]))
        == canonical_platform(payload["platform"])
    )


def styles_match(sheet_style: str, order_style: str) -> bool:
    if str(order_style or "").strip().upper() in UNKNOWN_STYLE_CODES:
        return True
    return sheet_style_matches(sheet_style, order_style)






def dates_within_a_day(sheet_date: str, order_date: str) -> bool:
    try:
        first = date.fromisoformat(normalize_sheet_date(sheet_date))
        second = date.fromisoformat(order_date)
    except ValueError:
        return False
    return abs((first - second).days) <= SALE_DATE_TOLERANCE_DAYS


def canonical_platform(value: str) -> str:
    text = " ".join(str(value or "").split()).lower()
    return PLATFORM_ALIASES.get(text, text)


def sales_by_other_columns(header_row: list) -> dict[str, int | None]:
    headers = {normalize_header(value): index for index, value in enumerate(header_row, start=1)}
    columns = {name: headers.get(normalize_header(header)) for name, header in SALES_BY_OTHER_HEADERS.items()}
    missing = [SALES_BY_OTHER_HEADERS[name] for name, column in columns.items() if column is None]
    if missing:
        raise ValueError(f"Sales by Other is missing column(s): {', '.join(missing)}")
    # Optional: without it, partner sales are labelled but not recorded.
    columns["order_number"] = headers.get(normalize_header(SALES_BY_OTHER_ORDER_HEADER))
    return columns


def other_order_number(row: list, columns: dict[str, int | None]) -> str:
    if not columns.get("order_number"):
        return ""
    return sheet_value(row, columns["order_number"]).strip().upper()


def sync_other_order_numbers(
    other_sheet,
    rows_read: list[list],
    assignments: list[tuple[int, str]],
) -> tuple[int, list[int], list[str]]:
    """Write order numbers into Sales by Other. A row is written only if it
    still holds the sale it held when matched and its cell is still empty.
    Returns (cells written, rows that changed, missing columns)."""

    current = other_sheet.get_all_values()
    columns = sales_by_other_columns(current[0] if current else [])
    if not columns["order_number"]:
        return 0, [], [f"{SALES_BY_OTHER_ORDER_HEADER} (in {SALES_BY_OTHER_WORKSHEET})"]
    columns_read = sales_by_other_columns(rows_read[0])
    writes, changed = [], []
    for row_number, order_number in assignments:
        before = rows_read[row_number - 1] if row_number <= len(rows_read) else []
        now = current[row_number - 1] if row_number <= len(current) else []
        same_sale = bool(now) and all(
            sheet_value(before, columns_read[name]) == sheet_value(now, columns[name])
            for name in SALES_BY_OTHER_HEADERS
        )
        if not same_sale or other_order_number(now, columns):
            changed.append(row_number)
            continue
        writes.append((row_number, order_number))
    write_column_cells(other_sheet, columns["order_number"], writes)
    return len(writes), changed, []




def history_start(units) -> date:
    dates = []
    for unit in units:
        try:
            dates.append(datetime.strptime(unit.purchase_date.strip(), "%m/%d/%Y").date())
        except (AttributeError, ValueError):
            continue
    return min(dates, default=DEFAULT_HISTORY_START)


def utc_today() -> date:
    return datetime.now(timezone.utc).date()
