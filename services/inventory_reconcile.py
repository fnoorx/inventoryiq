"""Sheet -> database reconcile, matched only by inventory ID.

This is the only path for Sheet edits to reach the database. It never writes
to the Sheet. A dry run computes the diff without writing anything; an apply
writes every change with an audit row in one transaction.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from services.inventory_repository import (
    FieldChange,
    InventoryRepository,
    InventoryUnit,
    SOLD_STATUS,
    is_valid_inventory_id,
)
from services.inventory_service import (
    inventory_sheet_data_rows,
    parse_sheet_date,
    parse_sheet_money,
    storage_date,
    require_sheet_cost,
    sheet_value,
)
from services.sheets import get_inventory_sheet, resolve_sheet_columns, sheet_write_text
from services.inventory_jobs import one_at_a_time


RECONCILE_SOURCE = "sheet"
CENT = Decimal("0.01")
RECONCILE_REQUIRED_FIELDS = (
    "location",
    "purchase_date",
    "item_type",
    "inventory_id",
    "status",
    "style_code",
    "product_name",
    "size",
    "price_paid",
    "total_cost",
)
TEXT_FIELDS = ("status", "style_code", "product_name", "size", "location", "item_type")
COST_FIELDS = (("price_paid", "Price Paid"), ("total_cost", "Total Cost"))
# Read when the column exists; a blank cell erases these only on a unit that
# is not Sold (that is how a mistaken sale is undone).
SALE_FIELDS = ("sale_date", "platform", "payout")
# Set by a reviewed InventoryIQ cost/floor correction that left a linked ask
# below (or unverified against) the new floor. Only a separate reviewed listing
# action lifts them; reconcile keeps the block rather than silently clearing it.
APP_ASK_BLOCK_REASONS = (
    "Ask below new floor — review listing",
    "Ask not verified against new floor — review listing",
)


@dataclass(frozen=True)
class RowChange:
    row: int
    inventory_id: str
    field: str
    old_value: object
    new_value: object


@dataclass
class ReconcileResult:
    applied: bool = False
    changes: list[RowChange] = field(default_factory=list)
    blocked: list[dict] = field(default_factory=list)
    unblocked: list[dict] = field(default_factory=list)
    blank_text_cells: list[dict] = field(default_factory=list)
    unreadable_cells: list[dict] = field(default_factory=list)
    # Fields the bot changed that the Sheet has not received yet; not read back.
    pending_skipped: list[dict] = field(default_factory=list)
    missing_ids: list[int] = field(default_factory=list)
    malformed_ids: list[dict] = field(default_factory=list)
    duplicate_ids: list[dict] = field(default_factory=list)
    unknown_ids: list[dict] = field(default_factory=list)
    missing_from_sheet: list[str] = field(default_factory=list)
    missing_cost_units: list[dict] = field(default_factory=list)
    # Rows whose style code AND size both differ from the unit: probably another
    # shoe holding this ID (a misplaced ID); nothing is changed for them.
    different_shoe: list[dict] = field(default_factory=list)
    # Units on identity hold whose row is still another shoe: nothing changed.
    identity_held: list[dict] = field(default_factory=list)
    # Units whose ID is back on their own shoe's row: the hold is lifted.
    holds_cleared: list[str] = field(default_factory=list)
    floor_override_column_missing: bool = False
    applied_ids: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)

    @property
    def changed_unit_count(self) -> int:
        return len({change.inventory_id for change in self.changes})


@one_at_a_time("reconcile")
def reconcile_sheet_to_db(
    *,
    apply: bool = False,
    sheet=None,
    repository: InventoryRepository | None = None,
    database_path: str | Path | None = None,
) -> ReconcileResult:
    repository = repository or InventoryRepository(database_path)
    resolved_sheet = sheet or get_inventory_sheet()
    rows = resolved_sheet.get_all_values()
    units = {unit.inventory_id: unit for unit in repository.list_units()}

    result, changes_by_id = compute_reconcile(rows, units)
    if apply:
        result.applied_ids, result.conflicts = repository.apply_field_changes(
            changes_by_id,
            source=RECONCILE_SOURCE,
        )
        result.applied = True
    return result


def compute_reconcile(
    rows: list[list],
    units: dict[str, InventoryUnit],
) -> tuple[ReconcileResult, dict[str, list[FieldChange]]]:
    columns = resolve_sheet_columns(
        rows[0] if rows else [],
        required=RECONCILE_REQUIRED_FIELDS,
    )
    result = ReconcileResult(floor_override_column_missing="floor_override" not in columns)

    rows_by_id: dict[str, list[tuple[int, list]]] = {}
    for row_number, row in inventory_sheet_data_rows(rows, columns["location"]):
        inventory_id = sheet_value(row, columns["inventory_id"]).upper()
        if not inventory_id:
            result.missing_ids.append(row_number)
        elif not is_valid_inventory_id(inventory_id):
            result.malformed_ids.append({"row": row_number, "inventory_id": inventory_id})
        else:
            rows_by_id.setdefault(inventory_id, []).append((row_number, row))

    changes_by_id: dict[str, list[FieldChange]] = {}
    for inventory_id, matches in rows_by_id.items():
        if len(matches) > 1:
            # Never guess which duplicate row is right: skip all of them.
            result.duplicate_ids.append(
                {
                    "inventory_id": inventory_id,
                    "rows": [row_number for row_number, _ in matches],
                }
            )
            continue
        row_number, row = matches[0]
        unit = units.get(inventory_id)
        if unit is None:
            result.unknown_ids.append({"row": row_number, "inventory_id": inventory_id})
            continue
        if unit.status.strip().lower() == "deleted" or set(unit.pending_sheet_fields) & {"__delete__", "__restore__"}:
            result.pending_skipped.append({"inventory_id": inventory_id,
                "fields": ["inventory_lifecycle"], "reason": "Use reviewed Delete/Restore recovery."})
            continue
        if sheet_value(row, columns["status"]).strip().lower() == "deleted":
            result.pending_skipped.append({"inventory_id": inventory_id,
                "fields": ["status"], "reason": "Use the reviewed Delete action."})
            continue
        if unit.identity_hold:
            if not row_is_units_shoe(row, columns, unit):
                result.identity_held.append(
                    {"row": row_number, "inventory_id": inventory_id, "reason": unit.identity_hold}
                )
                continue
            # The ID is back on its own shoe's row: lift the hold, then reconcile as usual.
            result.holds_cleared.append(inventory_id)
            result.changes.append(RowChange(row_number, inventory_id, "identity_hold", unit.identity_hold, None))
            changes = [FieldChange("identity_hold", unit.identity_hold, None)]
            changes += reconcile_unit(replace(unit, identity_hold=None), row, row_number, columns, result)
        else:
            changes = reconcile_unit(unit, row, row_number, columns, result)
        if changes:
            changes_by_id[inventory_id] = changes

    result.missing_from_sheet = sorted(inventory_id for inventory_id, unit in units.items()
        if inventory_id not in rows_by_id and unit.status.strip().lower() != "deleted"
        and not set(unit.pending_sheet_fields) & {"__delete__", "__restore__"})
    result.missing_cost_units = missing_cost_units(units, changes_by_id, rows_by_id)
    return result, changes_by_id


def row_is_units_shoe(row: list, columns: dict[str, int], unit: InventoryUnit) -> bool:
    return (
        sheet_value(row, columns["style_code"]).upper() == unit.style_code.strip().upper()
        and sheet_value(row, columns["size"]).upper() == unit.size.strip().upper()
    )


def reconcile_unit(
    unit: InventoryUnit,
    row: list,
    row_number: int,
    columns: dict[str, int],
    result: ReconcileResult,
) -> list[FieldChange]:
    changes: list[FieldChange] = []
    block_reasons: list[str] = []
    pending = set(unit.pending_sheet_fields)
    if pending:
        result.pending_skipped.append({"inventory_id": unit.inventory_id, "fields": sorted(pending)})

    def note(entries: list[dict], field_name: str, **extra) -> None:
        entries.append({"row": row_number, "inventory_id": unit.inventory_id, "field": field_name, **extra})

    for field_name in TEXT_FIELDS:
        if field_name in pending:
            continue
        sheet_text = sheet_value(row, columns[field_name])
        if field_name == "style_code":
            sheet_text = sheet_text.upper()
        current = getattr(unit, field_name)
        if (sheet_text == current or (field_name == "product_name"
                and sheet_write_text(field_name, sheet_text) == sheet_write_text(field_name, current))):
            continue
        if not sheet_text:
            # A blank cell never erases a value the database already has.
            result.blank_text_cells.append(
                {"row": row_number, "inventory_id": unit.inventory_id, "field": field_name}
            )
            continue
        changes.append(FieldChange(field_name, current, sheet_text))

    purchased = parse_sheet_date(sheet_value(row, columns["purchase_date"]))
    if purchased is None:
        # Required in the database: never blanked, never guessed.
        note(result.unreadable_cells, "purchase_date", value=sheet_value(row, columns["purchase_date"]))
    elif storage_date(purchased) != unit.purchase_date:
        changes.append(FieldChange("purchase_date", unit.purchase_date, storage_date(purchased)))

    status = next((c.new_value for c in changes if c.field == "status"), unit.status)
    sold = status.strip().lower() == SOLD_STATUS.lower()
    for field_name in SALE_FIELDS:
        if field_name not in columns or field_name in pending:
            continue
        shown = sheet_value(row, columns[field_name])
        try:
            value = sale_field_value(field_name, shown)
        except ValueError:
            note(result.unreadable_cells, field_name, value=shown)
            continue
        current = getattr(unit, field_name)
        if value == current:
            continue
        if value is None and sold:
            # A Sold unit keeps its sale details when a cell is blank.
            note(result.blank_text_cells, field_name)
            continue
        changes.append(FieldChange(field_name, current, value))

    for field_name, label in COST_FIELDS:
        try:
            amount = to_cents(require_sheet_cost(sheet_value(row, columns[field_name]), label))
        except ValueError as exc:
            # Leave the database value alone and block repricing instead.
            block_reasons.append(str(exc))
            continue
        current = getattr(unit, field_name)
        if current != amount:
            changes.append(FieldChange(field_name, current, amount))

    if "floor_override" in columns:
        try:
            override = parse_sheet_money(sheet_value(row, columns["floor_override"]))
        except ValueError as exc:
            block_reasons.append(f"Floor Override {exc}")
        else:
            if override is not None and override <= 0:
                block_reasons.append("Floor Override must be greater than $0")
            else:
                new_override = to_cents(override) if override is not None else None
                if new_override != unit.floor_override:
                    changes.append(
                        FieldChange("floor_override", unit.floor_override, new_override)
                    )

    changed = {change.field: change.new_value for change in changes}
    if "style_code" in changed and "size" in changed:
        # A typo fix changes one of them. Both at once looks like another shoe
        # holding this ID; copying it would swap the unit's identity and cost.
        entry = {
            "row": row_number,
            "inventory_id": unit.inventory_id,
            "unit": f"{unit.style_code} {unit.size}",
            "row_shoe": f"{changed['style_code']} {changed['size']}",
        }
        result.different_shoe.append(entry)
        # Remembered on the unit, so a later run can't take the row in parts.
        reason = (
            f"{unit.inventory_id} is on row {row_number} ({entry['row_shoe']}); "
            f"move it to the {unit.style_code} size {unit.size} row"
        )
        result.changes.append(RowChange(row_number, unit.inventory_id, "identity_hold", None, reason))
        return [FieldChange("identity_hold", None, reason)]

    for change in changes:
        result.changes.append(
            RowChange(
                row=row_number,
                inventory_id=unit.inventory_id,
                field=change.field,
                old_value=change.old_value,
                new_value=change.new_value,
            )
        )

    held = [
        held_reason for held_reason in APP_ASK_BLOCK_REASONS
        if unit.repricer_blocked and held_reason in (unit.repricer_block_reason or "")
    ]
    blocked = bool(block_reasons or held)
    reason = "; ".join(block_reasons + held) or None
    if blocked != unit.repricer_blocked:
        changes.append(FieldChange("repricer_blocked", unit.repricer_blocked, blocked))
    if reason != unit.repricer_block_reason:
        changes.append(FieldChange("repricer_block_reason", unit.repricer_block_reason, reason))
    if blocked:
        result.blocked.append(
            {
                "row": row_number,
                "inventory_id": unit.inventory_id,
                "reason": reason,
                "new": not unit.repricer_blocked,
            }
        )
    elif unit.repricer_blocked:
        result.unblocked.append({"row": row_number, "inventory_id": unit.inventory_id})

    return changes


def sale_field_value(field_name: str, shown: str):
    """The database value for a Sheet sale cell; None when blank.
    Raises ValueError when the cell cannot be read."""

    if not shown:
        return None
    if field_name == "sale_date":
        day = parse_sheet_date(shown)
        if day is None:
            raise ValueError(shown)
        return storage_date(day)
    if field_name == "payout":
        amount = parse_sheet_money(shown)
        return to_cents(amount) if amount is not None else None
    return shown


def missing_cost_units(
    units: dict[str, InventoryUnit],
    changes_by_id: dict[str, list[FieldChange]],
    rows_by_id: dict[str, list[tuple[int, list]]],
) -> list[dict]:
    """Units still without a positive cost after this reconcile's changes."""

    missing = []
    for inventory_id, unit in sorted(units.items()):
        if unit.status.strip().lower() == "deleted" or set(unit.pending_sheet_fields) & {"__delete__", "__restore__"}:
            continue
        pending = {
            change.field: change.new_value for change in changes_by_id.get(inventory_id, [])
        }
        price_paid = pending.get("price_paid", unit.price_paid)
        total_cost = pending.get("total_cost", unit.total_cost)
        if price_paid is not None and price_paid > 0 and total_cost is not None and total_cost > 0:
            continue
        sheet_rows = rows_by_id.get(inventory_id, [])
        missing.append(
            {
                "inventory_id": inventory_id,
                "row": sheet_rows[0][0] if len(sheet_rows) == 1 else None,
                "status": unit.status,
                "style_code": unit.style_code,
                "size": unit.size,
                "total_cost": total_cost,
            }
        )
    return missing


def to_cents(amount: Decimal) -> Decimal:
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)
