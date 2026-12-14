"""Write database values into the Sheet, finding each unit's row by inventory ID.

The database is the source of truth. The bot changes it first (in one
transaction that also records which Sheet fields are pending), then copies the
values here. A row number is only used for the instant between reading the
Inventory ID column and writing: every write reads the column fresh, writes,
then reads it again to confirm each ID is still on the row written. If rows
moved in between, the unit whose row was hit is queued for a rewrite from the
database and the intended unit stays pending, so the Sheet heals on the next
run. Values are written as if typed (dates become dates, payouts numbers).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from services.inventory_repository import InventoryRepository, is_valid_inventory_id
from services.inventory_service import parse_sheet_date, parse_sheet_money, sheet_value
from services.sheets import SHEET_FIELD_HEADERS, column_letter, resolve_sheet_columns, sheet_write_text

USER_ENTERED = "USER_ENTERED"
DATE_FIELDS = {"sale_date", "purchase_date"}
MONEY_FIELDS = {"payout", "min_ask"}


@dataclass
class SheetWriteResult:
    # inventory ID -> {field: value written}
    written: dict[str, dict[str, object]] = field(default_factory=dict)
    not_in_sheet: list[str] = field(default_factory=list)
    duplicate_rows: list[str] = field(default_factory=list)
    # Units whose row moved during the write; they stay pending.
    moved: list[str] = field(default_factory=list)
    # Units whose row received another unit's values; queued for a rewrite.
    overwritten: dict[str, list[str]] = field(default_factory=dict)
    missing_columns: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def cells_written(self) -> int:
        return sum(len(fields) for fields in self.written.values())


def write_unit_fields(
    sheet,
    values_by_id: dict[str, dict[str, object]],
    *,
    skip_unchanged: bool = False,
) -> SheetWriteResult:
    """Write each unit's fields into its row. With ``skip_unchanged``, cells
    already showing the value are left alone (used for whole-column repairs)."""

    result = SheetWriteResult()
    if not values_by_id:
        return result
    rows = sheet.get_all_values()
    columns = resolve_sheet_columns(rows[0] if rows else [], required=("inventory_id",))
    rows_by_id: dict[str, list[int]] = {}
    for row_number, row in enumerate(rows[1:], start=2):
        rows_by_id.setdefault(sheet_value(row, columns["inventory_id"]).upper(), []).append(row_number)

    missing = set()
    updates = []
    targets: dict[str, tuple[int, dict[str, object]]] = {}
    for inventory_id, fields in sorted(values_by_id.items()):
        row_numbers = rows_by_id.get(inventory_id, [])
        if not row_numbers:
            result.not_in_sheet.append(inventory_id)
            continue
        if len(row_numbers) > 1:
            result.duplicate_rows.append(inventory_id)
            continue
        row_number = row_numbers[0]
        row = rows[row_number - 1]
        wrote: dict[str, object] = {}
        for field_name, value in fields.items():
            column = columns.get(field_name)
            if column is None:
                missing.add(SHEET_FIELD_HEADERS[field_name])
                continue
            # Counted as written either way: the Sheet holds the value.
            wrote[field_name] = value
            text = sheet_write_text(field_name, value)
            shown = sheet_value(row, column)
            if skip_unchanged and (shown == text if field_name == "product_name"
                                   else shows_value(field_name, shown, value)):
                continue
            updates.append(
                {
                    "range": f"{column_letter(column)}{row_number}",
                    "values": [[text]],
                }
            )
        targets[inventory_id] = (row_number, wrote)
    result.missing_columns = sorted(missing)
    if not updates:
        result.written = {inventory_id: wrote for inventory_id, (_, wrote) in targets.items()}
        return result

    sheet.batch_update(updates, value_input_option=USER_ENTERED)
    # Confirm every row written still holds the unit it was written for.
    ids_now = [str(value).strip().upper() for value in sheet.col_values(columns["inventory_id"])]
    for inventory_id, (row_number, wrote) in targets.items():
        holder = ids_now[row_number - 1] if row_number <= len(ids_now) else ""
        if holder == inventory_id:
            result.written[inventory_id] = wrote
            continue
        result.moved.append(inventory_id)
        if is_valid_inventory_id(holder):
            result.overwritten[holder] = sorted(wrote)
    return result


def flush_pending(
    sheet,
    repository: InventoryRepository,
    inventory_ids=None,
) -> SheetWriteResult:
    """Write every pending field (or only those of ``inventory_ids``) from the
    database into the Sheet and clear what was written."""

    units = repository.list_pending_fields()
    wanted = None if inventory_ids is None else {i.upper() for i in inventory_ids}
    # A unit on identity hold stays pending: its ID's row is another shoe.
    values_by_id = {
        unit.inventory_id: {name: getattr(unit, name) for name in unit.pending_sheet_fields}
        for unit in units
        if unit.pending_sheet_fields and not unit.identity_hold
        and unit.status.strip().lower() != "deleted"
        and not set(unit.pending_sheet_fields) & {"__delete__", "__restore__"}
        and (wanted is None or unit.inventory_id in wanted)
    }
    try:
        result = write_unit_fields(sheet, values_by_id)
    except Exception as exc:
        # Everything stays pending; the next run retries.
        return SheetWriteResult(error=str(exc))
    for inventory_id, wrote in result.written.items():
        repository.clear_sheet_pending(inventory_id, wrote)
    for inventory_id, fields in result.overwritten.items():
        repository.add_sheet_pending(inventory_id, fields)
    return result


def repair_bot_columns(sheet, repository: InventoryRepository) -> SheetWriteResult:
    """Make the StockX Listing ID and Order Number columns match the database.

    Listing IDs are wholly bot-owned, so a stale cell is blanked. An order
    number is only written, never blanked: a hand-typed one is left alone.
    """

    values_by_id = {}
    for inventory_id, listing_id, order_number in repository.sheet_links():
        values = {"stockx_listing_id": listing_id}
        if order_number:
            values["order_number"] = order_number
        values_by_id[inventory_id] = values
    try:
        result = write_unit_fields(sheet, values_by_id, skip_unchanged=True)
    except Exception as exc:
        return SheetWriteResult(error=str(exc))
    for inventory_id, fields in result.overwritten.items():
        repository.add_sheet_pending(inventory_id, fields)
    return result


def shows_value(field_name: str, shown: str, value) -> bool:
    if field_name in DATE_FIELDS:
        return parse_sheet_date(shown) == parse_sheet_date(value)
    if field_name in MONEY_FIELDS:
        try:
            return parse_sheet_money(shown) == (Decimal(str(value)) if value is not None else None)
        except ValueError:
            return False
    return sheet_write_text(field_name, shown) == sheet_write_text(field_name, value)
