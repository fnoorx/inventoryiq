"""Pure review of an existing Sales row; this module cannot perform writes.

The caller must obtain complete, freshly materialized tab and database snapshots.
A digest binds the entire supplied state and is not an authorization or a lock.
Purchase appends deliberately remain unavailable pending historical duplicate review.
"""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json

from services.inventory_repository import is_valid_inventory_id
from services.sheets import resolve_sheet_columns

REQUIRED_TABS = frozenset({"Sales", "Sales by Other", "ITEMS ON HOLD"})
SALE_FIELDS = ("status", "sale_date", "platform", "payout")
IDENTITY_FIELDS = ("product_name", "style_code", "size")


@dataclass(frozen=True)
class SaleMirrorPlan:
    inventory_id: str
    snapshot_digest: str
    # Exact raw old/new cell text. The caller must persist the complete snapshots
    # and these values as undo evidence before any separately approved write.
    changes: tuple[tuple[str, str, str], ...]


def _cell(row, column):
    return row[column - 1] if len(row) >= column else ""


def review_direct_sale(*, inventory_id, inventory_snapshot, tabs, expected_old):
    """Build a review only; no Sheet client, database connection or write path.

    expected_old is explicit evidence captured before the DB-first sale, not a
    guessed blank or a value read from the current Sheet during this review.
    """
    if not is_valid_inventory_id(inventory_id):
        raise ValueError("An exact permanent inventory ID is required.")
    if not isinstance(inventory_snapshot, list) or any(not isinstance(u, dict) for u in inventory_snapshot):
        raise ValueError("A complete inventory snapshot is required.")
    if not isinstance(tabs, dict) or not REQUIRED_TABS <= tabs.keys():
        raise ValueError("Complete Sales, Sales by Other and ITEMS ON HOLD snapshots are required.")
    if any(not isinstance(rows, list) or not rows or any(
            not isinstance(row, list) or any(not isinstance(cell, str) for cell in row)
            for row in rows) for rows in tabs.values()):
        raise ValueError("Each tab snapshot must contain text rows and a header.")
    if not isinstance(expected_old, dict) or set(expected_old) != set(SALE_FIELDS) or any(
            not isinstance(value, str) for value in expected_old.values()):
        raise ValueError("Explicit previous values for every sale field are required.")
    matches = [u for u in inventory_snapshot if u.get("inventory_id") == inventory_id]
    if len(matches) != 1:
        raise ValueError("Inventory ID must occur exactly once in the database snapshot.")
    unit = matches[0]
    if unit.get("identity_hold") or unit.get("status") != "Sold" or unit.get("platform") != "Direct":
        raise ValueError("A sold Direct unit without an identity hold is required.")
    if not isinstance(unit.get("sale_date"), str) or not unit["sale_date"]:
        raise ValueError("A reviewed Toronto sale date is required.")
    try:
        parsed_date = datetime.strptime(unit["sale_date"], "%m/%d/%Y")
        if parsed_date.strftime("%m/%d/%Y") != unit["sale_date"]:
            raise ValueError
    except ValueError:
        raise ValueError("A reviewed Toronto sale date is required.") from None
    raw_payout = unit.get("payout")
    if raw_payout is None or isinstance(raw_payout, (float, bool)):
        raise ValueError("An exact reviewed payout is required.")
    try:
        payout = Decimal(str(raw_payout))
        if not payout.is_finite() or payout < 0 or payout != payout.quantize(Decimal("0.01")):
            raise ValueError
    except (InvalidOperation, ValueError):
        raise ValueError("An exact reviewed payout is required.") from None
    sales = tabs["Sales"]
    columns = resolve_sheet_columns(sales[0], required=("inventory_id", *IDENTITY_FIELDS, *SALE_FIELDS))
    rows = [row for row in sales[1:] if _cell(row, columns["inventory_id"]).strip().upper() == inventory_id]
    if len(rows) != 1:
        raise ValueError("Sales must contain exactly one row for the inventory ID; append is disabled.")
    row = rows[0]
    for field in IDENTITY_FIELDS:
        value = unit.get(field)
        if not isinstance(value, str) or not value or _cell(row, columns[field]) != value:
            raise ValueError("Sales row identity differs from the database; review is required.")
    for field in SALE_FIELDS:
        if _cell(row, columns[field]) != expected_old[field]:
            raise ValueError("A sale field changed since the prior review.")
    desired = {"status": "Sold", "sale_date": unit["sale_date"], "platform": "Direct",
               "payout": format(payout, ".2f")}
    changes = tuple((field, expected_old[field], desired[field]) for field in SALE_FIELDS
                    if expected_old[field] != desired[field])
    state = {"inventory": inventory_snapshot, "tabs": tabs, "inventory_id": inventory_id,
             "expected_old": expected_old}
    digest = sha256(json.dumps(state, sort_keys=True, default=str, ensure_ascii=False,
                               separators=(",", ":")).encode("utf-8")).hexdigest()
    return SaleMirrorPlan(inventory_id, digest, changes)
