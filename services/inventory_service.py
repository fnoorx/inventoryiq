"""Reusable inventory creation, Sheet synchronization, retry, and backfill flows."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re

from services.inventory_repository import (
    FieldChange,
    InventoryRepository,
    InventoryUnit,
    InventoryUnitInput,
    LIFECYCLE_PENDING_FIELDS,
    SOLD_STATUS,
    SYNCED,
    is_valid_inventory_id,
)
from services.sheets import (
    append_inventory_batch,
    append_row,
    ensure_inventory_id_column,
    find_inventory_id_row,
    get_inventory_sheet,
    resolve_sheet_columns,
    verify_inventory_mirror,
    write_inventory_ids_batch,
)
from services.inventory_jobs import one_at_a_time


@dataclass(frozen=True)
class InventoryCreationResult:
    item: InventoryUnit
    created: bool
    sheet_synced: bool
    sheet_error: str | None = None


@dataclass(frozen=True)
class InventoryRetryResult:
    inventory_id: str
    sheet_synced: bool
    already_synced: bool = False
    sheet_row: int | None = None
    error: str | None = None


@dataclass
class InventoryBackfillResult:
    assigned: list[dict] = field(default_factory=list)
    valid_existing: list[dict] = field(default_factory=list)
    imported_existing: list[dict] = field(default_factory=list)
    malformed_ids: list[dict] = field(default_factory=list)
    duplicate_ids: list[dict] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)
    duplicates_after_write: list[str] = field(default_factory=list)
    unplaced_units: list[str] = field(default_factory=list)
    # Rows that changed (moved, sorted, edited) between reading and writing; their
    # new unit was not written there and is reported as unplaced.
    changed_rows: list[dict] = field(default_factory=list)
    # A new ID that ended up on a row that is not its shoe after writing.
    misplaced_after_write: list[dict] = field(default_factory=list)


BACKFILL_WRITE_BATCH_SIZE = 200
SHEET_UNIT_REQUIRED_FIELDS = (
    "location",
    "purchase_date",
    "status",
    "item_type",
    "style_code",
    "product_name",
    "size",
    "price_paid",
    "total_cost",
)


def purchase_mirror_values(item):
    return {field: getattr(item, field) for field in (*SHEET_UNIT_REQUIRED_FIELDS, "receipt_reference")}


def sync_inventory_batch_to_sheet(items, *, sheet, repository):
    pending = [item for item in items if not item.identity_hold and item.status.strip().lower() != "deleted"
               and not LIFECYCLE_PENDING_FIELDS.intersection(item.pending_sheet_fields)]
    if not pending:
        return
    expected = {item.inventory_id: purchase_mirror_values(item) for item in pending}
    existing_only = {item.inventory_id for item in pending if item.sheet_row is not None}
    try:
        for purchase in expected.values():
            require_sheet_cost(purchase["price_paid"], "Price Paid")
            require_sheet_cost(purchase["total_cost"], "Total Cost")
        rows = append_inventory_batch(sheet, expected, existing_only=existing_only)
    except Exception as exc:
        for item in pending:
            repository.mark_sheet_sync_failed(item.inventory_id, exc)
        return
    for inventory_id, row in rows.items():
        repository.mark_sheet_synced(inventory_id, row)


@one_at_a_time("purchase intake")
def create_inventory_unit(
    values: InventoryUnitInput,
    source_message_id: str | int | None = None,
    *,
    app_request_id: str | None = None,
    sheet=None,
    repository: InventoryRepository | None = None,
    database_path: str | Path | None = None,
) -> InventoryCreationResult:
    """Create one physical unit, then mirror it to Sheets with the same ID.

    Accepts already-resolved product data. Callers may supply either an
    ``app_request_id`` or a source message ID, never both.
    """

    repository = repository or InventoryRepository(database_path)
    item, created = repository.create_unit(
        values, source_message_id=source_message_id, app_request_id=app_request_id
    )

    if item.sheet_sync_status == SYNCED:
        return InventoryCreationResult(item=item, created=created, sheet_synced=True)

    retry_result = sync_inventory_unit_to_sheet(item, sheet=sheet, repository=repository)
    refreshed = repository.get(item.inventory_id) or item
    return InventoryCreationResult(
        item=refreshed,
        created=created,
        sheet_synced=retry_result.sheet_synced,
        sheet_error=retry_result.error,
    )


def sync_inventory_unit_to_sheet(
    item: InventoryUnit,
    *,
    sheet=None,
    repository: InventoryRepository,
) -> InventoryRetryResult:
    if item.status.strip().lower() == "deleted" or set(item.pending_sheet_fields) & {"__delete__", "__restore__"}:
        return InventoryRetryResult(inventory_id=item.inventory_id, sheet_synced=False,
            sheet_row=item.sheet_row, error="Use the reviewed Delete/Restore action.")
    try:
        for label, amount in (("Price Paid", item.price_paid), ("Total Cost", item.total_cost)):
            try:
                value = Decimal(str(amount))
                if not value.is_finite() or value <= 0:
                    raise ValueError
            except (InvalidOperation, ValueError):
                raise ValueError(f"{label} must be a positive known amount") from None
        resolved_sheet = sheet or get_inventory_sheet()
        if item.sheet_row is not None:
            inventory_id_column = ensure_inventory_id_column(resolved_sheet)
            existing_row = find_inventory_id_row(
                resolved_sheet,
                item.inventory_id,
                inventory_id_column,
            )
            if existing_row is None:
                # Never write into a stored row number: rows move. A unit whose
                # ID never reached its row is replaced, not repaired in place.
                raise ValueError(
                    f"{item.inventory_id} is not in the Sheet. If its row is there without "
                    f"an ID, run `inventory sync` to give that row a new ID, "
                    f"then `inventory delete {item.inventory_id} CONFIRM`."
                )
            sheet_row = verify_inventory_mirror(resolved_sheet, item.inventory_id, purchase_mirror_values(item))
        else:
            row = append_row(
                item.location,
                item.purchase_date,
                item.item_type,
                item.style_code,
                item.product_name,
                item.size,
                item.price_paid,
                sheet=resolved_sheet,
                inventory_id=item.inventory_id,
                receipt_reference=item.receipt_reference,
                total_cost=item.total_cost,
                status=item.status,
            )
            sheet_row = int(row["sheet_row"])
        repository.mark_sheet_synced(item.inventory_id, sheet_row)
        return InventoryRetryResult(
            inventory_id=item.inventory_id,
            sheet_synced=True,
            sheet_row=sheet_row,
        )
    except Exception as exc:
        repository.mark_sheet_sync_failed(item.inventory_id, exc)
        return InventoryRetryResult(
            inventory_id=item.inventory_id,
            sheet_synced=False,
            sheet_row=item.sheet_row,
            error=str(exc),
        )


@one_at_a_time("Sheet retry")
def retry_inventory_sheet_sync(
    inventory_id: str | None = None,
    *,
    sheet=None,
    repository: InventoryRepository | None = None,
    database_path: str | Path | None = None,
) -> list[InventoryRetryResult]:
    repository = repository or InventoryRepository(database_path)

    if inventory_id:
        item = repository.get(inventory_id)
        if item is None:
            raise ValueError(f"Inventory item `{inventory_id}` was not found.")
        if item.sheet_sync_status == SYNCED:
            return [
                InventoryRetryResult(
                    inventory_id=item.inventory_id,
                    sheet_synced=True,
                    already_synced=True,
                    sheet_row=item.sheet_row,
                )
            ]
        items = [item]
    else:
        items = repository.list_retry_pending()

    if not items:
        return []

    resolved_sheet = sheet or get_inventory_sheet()
    return [
        sync_inventory_unit_to_sheet(item, sheet=resolved_sheet, repository=repository)
        for item in items
    ]


def check_inventory_removal(
    inventory_id: str,
    *,
    sheet=None,
    repository: InventoryRepository | None = None,
    database_path: str | Path | None = None,
) -> InventoryUnit:
    """Return the unit if it may be removed; raise ValueError explaining why not.

    A unit may be removed only after its Sheet row is gone, so a mistyped ID
    can never delete a shoe that is still in the Sheet.
    """

    normalized_id = str(inventory_id or "").strip().upper()
    if not is_valid_inventory_id(normalized_id):
        raise ValueError(f"`{normalized_id or inventory_id}` is not a valid inventory ID.")
    repository = repository or InventoryRepository(database_path)
    item = repository.get(normalized_id)
    if item is None:
        raise ValueError(f"Inventory item `{normalized_id}` was not found.")
    if item.status.strip().lower() == SOLD_STATUS.lower():
        raise ValueError(f"`{normalized_id}` is Sold and cannot be removed.")

    rows = (sheet or get_inventory_sheet()).get_all_values()
    columns = resolve_sheet_columns(rows[0] if rows else [], required=("inventory_id",))
    sheet_rows = [
        row_number
        for row_number, row in enumerate(rows[1:], start=2)
        if sheet_value(row, columns["inventory_id"]).upper() == normalized_id
    ]
    if sheet_rows:
        rows_text = ", ".join(str(row_number) for row_number in sheet_rows)
        raise ValueError(
            f"`{normalized_id}` is still in the Sheet (row {rows_text}). "
            "Delete that row first, then run `inventory delete` again."
        )
    return item


@one_at_a_time("inventory delete")
def remove_inventory_unit(
    inventory_id: str,
    *,
    sheet=None,
    repository: InventoryRepository | None = None,
    database_path: str | Path | None = None,
) -> InventoryUnit:
    """Permanently delete a unit added by mistake. Its ID is never reused."""

    repository = repository or InventoryRepository(database_path)
    item = check_inventory_removal(inventory_id, sheet=sheet, repository=repository)
    return repository.delete_unit(item.inventory_id)


@one_at_a_time("backfill")
def backfill_inventory_ids(
    *,
    sheet=None,
    repository: InventoryRepository | None = None,
    database_path: str | Path | None = None,
) -> InventoryBackfillResult:
    """Backfill blank Sheet IDs while preserving and auditing existing IDs.

    Units are found only by inventory ID, never by row number: rows can be
    moved, inserted, deleted or sorted at will. A row without a valid ID always
    gets a new ID. If writing that ID to the Sheet fails, the new unit is left
    unplaced and reported (remove it with ``inventory delete``); it is never reused.
    """

    repository = repository or InventoryRepository(database_path)
    resolved_sheet = sheet or get_inventory_sheet()
    inventory_id_column = ensure_inventory_id_column(resolved_sheet)
    rows = resolved_sheet.get_all_values()
    columns = resolve_sheet_columns(
        rows[0] if rows else [],
        required=SHEET_UNIT_REQUIRED_FIELDS,
    )
    result = InventoryBackfillResult()

    rows_by_number = dict(inventory_sheet_data_rows(rows, columns["location"]))
    rows_by_id: dict[str, list[int]] = {}
    row_classification: dict[int, str] = {}
    for row_number, row in rows_by_number.items():
        existing_id = sheet_value(row, inventory_id_column).upper()
        if not existing_id:
            row_classification[row_number] = "blank"
        elif not is_valid_inventory_id(existing_id):
            row_classification[row_number] = "malformed"
            result.malformed_ids.append({"row": row_number, "inventory_id": existing_id})
        else:
            rows_by_id.setdefault(existing_id, []).append(row_number)
            row_classification[row_number] = "valid"
    # Every ID in the Sheet, so no write can create a second copy of one.
    ids_in_sheet = set(rows_by_id)

    for existing_id, id_rows in rows_by_id.items():
        if len(id_rows) == 1:
            continue
        # The database decides who owns the ID: the one row that is the same
        # shoe as the stored unit keeps it. Row position never decides, so when
        # no single row is that shoe, nothing changes and the user fixes it.
        unit = repository.get(existing_id)
        owners = [
            row_number
            for row_number in id_rows
            if unit is not None and row_is_unit(rows_by_number[row_number], columns, unit)
        ]
        if len(owners) == 1:
            for row_number in id_rows:
                if row_number != owners[0]:
                    row_classification[row_number] = "duplicate"
                    result.duplicate_ids.append(
                        {"row": row_number, "first_row": owners[0], "inventory_id": existing_id}
                    )
            continue
        rows_text = ", ".join(str(row_number) for row_number in id_rows)
        for row_number in id_rows:
            row_classification[row_number] = "unresolved"
            result.duplicate_ids.append({"row": row_number, "inventory_id": existing_id})
            result.failures.append(
                {
                    "row": row_number,
                    "inventory_id": existing_id,
                    "error": (
                        f"{existing_id} is on rows {rows_text} and the database cannot tell "
                        "which row is that unit (no single row matches its style code and "
                        "size); fix the Sheet. Nothing was changed."
                    ),
                }
            )

    del rows_by_id
    synced_rows = repository.synced_sheet_rows()
    pending_writes: list[dict] = []
    for row_number, row in rows_by_number.items():
        classification = row_classification[row_number]
        if classification == "unresolved":
            continue
        try:
            existing_id = sheet_value(row, inventory_id_column).upper()

            if classification == "valid":
                entry = {"row": row_number, "inventory_id": existing_id}
                if synced_rows.get(existing_id) == row_number:
                    # Preserve both timestamps when placement and sync state are unchanged.
                    result.valid_existing.append(entry)
                    continue
                if existing_id in synced_rows or repository.get(existing_id) is not None:
                    # A known unit's fields (costs included) change only through
                    # reconcile, which audits them and holds large batches.
                    repository.mark_sheet_synced(existing_id, row_number)
                else:
                    repository.import_unit(existing_id, inventory_input_from_sheet_row(row, columns), row_number)
                    result.imported_existing.append(entry)
                result.valid_existing.append(entry)
                continue

            values = inventory_input_from_sheet_row(row, columns)

            # Never look a unit up by row: a row without a valid ID is a new unit.
            item, _ = repository.create_unit(values, sheet_row=row_number)

            if classification == "malformed":
                audit_entry = next(
                    entry for entry in result.malformed_ids if entry["row"] == row_number
                )
                audit_entry["replacement_inventory_id"] = item.inventory_id
            elif classification == "duplicate":
                audit_entry = next(
                    entry for entry in result.duplicate_ids if entry["row"] == row_number
                )
                audit_entry["replacement_inventory_id"] = item.inventory_id
            pending_writes.append({"row": row_number, "item": item})
        except Exception as exc:
            result.failures.append(
                {
                    "row": row_number,
                    "inventory_id": sheet_value(row, inventory_id_column).upper() or None,
                    "error": str(exc),
                }
            )

    # Defense in depth: an ID already in the Sheet is never written to another row.
    safe_writes = []
    for entry in pending_writes:
        if entry["item"].inventory_id in ids_in_sheet:
            result.failures.append(
                {
                    "row": entry["row"],
                    "inventory_id": entry["item"].inventory_id,
                    "error": "that ID is already in the Sheet; it was not written to this row too",
                }
            )
        else:
            safe_writes.append(entry)
    pending_writes = safe_writes

    for start in range(0, len(pending_writes), BACKFILL_WRITE_BATCH_SIZE):
        batch = pending_writes[start : start + BACKFILL_WRITE_BATCH_SIZE]
        # Rows can move while units are created: write only into rows that still
        # hold the shoe (and ID cell) that was read. Never follow a moved row.
        current_rows = resolved_sheet.get_all_values()
        unchanged = []
        for entry in batch:
            snapshot = rows_by_number[entry["row"]]
            now = current_rows[entry["row"] - 1] if entry["row"] <= len(current_rows) else []
            if row_fingerprint(now, columns, inventory_id_column) == row_fingerprint(
                snapshot, columns, inventory_id_column
            ):
                unchanged.append(entry)
            else:
                result.changed_rows.append({"row": entry["row"], "inventory_id": entry["item"].inventory_id})
        batch = unchanged
        if not batch:
            continue
        try:
            write_inventory_ids_batch(
                resolved_sheet,
                inventory_id_column,
                [(entry["row"], entry["item"].inventory_id) for entry in batch],
            )
        except Exception as exc:
            for entry in batch:
                item = entry["item"]
                repository.mark_sheet_sync_failed(item.inventory_id, exc)
            result.failures.append(
                {
                    "row": batch[0]["row"],
                    "through_row": batch[-1]["row"],
                    "inventory_id": batch[0]["item"].inventory_id,
                    "error": str(exc),
                }
            )
            break

        for entry in batch:
            item = entry["item"]
            repository.mark_sheet_synced(item.inventory_id, entry["row"])
            result.assigned.append({"row": entry["row"], "inventory_id": item.inventory_id})

    # Units whose ID never reached the Sheet (a failed write): never reused.
    placed = ids_in_sheet | {entry["inventory_id"] for entry in result.assigned}
    result.unplaced_units = sorted(
        unit.inventory_id
        for unit in repository.list_retry_pending()
        if unit.inventory_id not in placed
    )

    if result.assigned:
        # Re-read the Sheet: any duplicate, or a new ID on a row that is not its
        # shoe, is reported loudly.
        rows_now = resolved_sheet.get_all_values()
        written = Counter(
            sheet_value(row, inventory_id_column).upper()
            for row in rows_now[1:]
            if sheet_value(row, inventory_id_column)
        )
        result.duplicates_after_write = sorted(
            inventory_id for inventory_id, count in written.items() if count > 1
        )
        rows_by_new_id = {
            sheet_value(row, inventory_id_column).upper(): (number, row)
            for number, row in enumerate(rows_now[1:], start=2)
        }
        for entry in result.assigned:
            snapshot = rows_by_number[entry["row"]]
            found = rows_by_new_id.get(entry["inventory_id"])
            if found is None or row_fingerprint(found[1], columns) != row_fingerprint(snapshot, columns):
                result.misplaced_after_write.append(
                    {"row": found[0] if found else None, "inventory_id": entry["inventory_id"]}
                )
                hold_misplaced_id(repository, entry["inventory_id"], found, columns)
    return result


def hold_misplaced_id(repository: InventoryRepository, inventory_id: str, found, columns) -> None:
    """Put the unit on identity hold until its ID is back on its own shoe's row."""
    unit = repository.get(inventory_id)
    if unit is None or unit.identity_hold:
        return
    where = (
        f"is on row {found[0]} ({' '.join(row_shoe(found[1], columns))})" if found else "is not in the Sheet"
    )
    reason = f"{inventory_id} {where}; move it to the {unit.style_code} size {unit.size} row"
    repository.apply_field_changes(
        {inventory_id: [FieldChange("identity_hold", None, reason)]}, source="backfill"
    )


# The cells that identify a physical unit on a row (plus the ID cell when asked).
FINGERPRINT_FIELDS = ("location", "purchase_date", "style_code", "product_name", "size", "price_paid")


def row_fingerprint(row: list, columns: dict[str, int], inventory_id_column: int | None = None) -> tuple:
    values = tuple(sheet_value(row, columns[name]) for name in FINGERPRINT_FIELDS if name in columns)
    if inventory_id_column is not None:
        values += (sheet_value(row, inventory_id_column).upper(),)
    return values


def row_shoe(row: list, columns: dict[str, int]) -> tuple[str, str]:
    return (
        sheet_value(row, columns["style_code"]).upper(),
        sheet_value(row, columns["size"]).upper(),
    )


def row_is_unit(row: list, columns: dict[str, int], unit: InventoryUnit) -> bool:
    """Whether a Sheet row is the same shoe as a database unit (style code and size)."""
    return row_shoe(row, columns) == (unit.style_code.strip().upper(), unit.size.strip().upper())


def inventory_sheet_data_rows(rows: list[list], location_column: int):
    for row_number, row in enumerate(rows[1:], start=2):
        # Location is the existing layout's row-presence marker.
        if sheet_value(row, location_column):
            yield row_number, row


def inventory_input_from_sheet_row(row: list, columns: dict[str, int]) -> InventoryUnitInput:
    # Both costs must be present: a blank cost is never treated as $0.
    price_paid = require_sheet_cost(sheet_value(row, columns["price_paid"]), "Price Paid")
    total_cost = require_sheet_cost(sheet_value(row, columns["total_cost"]), "Total Cost")
    # Stored as MM/DD/YYYY like purchase intake, so reconcile sees no format-only change;
    # a date that can't be read is kept as typed, never guessed.
    purchase_text = sheet_value(row, columns["purchase_date"])
    purchased = parse_sheet_date(purchase_text)
    return InventoryUnitInput(
        location=sheet_value(row, columns["location"]),
        purchase_date=storage_date(purchased) if purchased else purchase_text,
        status=sheet_value(row, columns["status"]) or "Pending",
        item_type=sheet_value(row, columns["item_type"]),
        style_code=sheet_value(row, columns["style_code"]).upper(),
        product_name=sheet_value(row, columns["product_name"]),
        size=sheet_value(row, columns["size"]),
        price_paid=price_paid,
        total_cost=total_cost,
        receipt_reference=sheet_value(row, columns["receipt_reference"]) if "receipt_reference" in columns else "",
    )


def parse_sheet_money(value: str) -> Decimal | None:
    """Parse a Sheet money cell. Blank or an accounting dash is ``None``, not 0."""

    text = str(value).strip().replace("$", "").replace(",", "")
    compact = "".join(text.split())
    if compact in {"", "-", "–", "—"}:
        return None
    try:
        amount = Decimal(compact)
    except InvalidOperation:
        raise ValueError(f"{str(value).strip()!r} is not a number") from None
    if not amount.is_finite():
        raise ValueError(f"{str(value).strip()!r} is not a number")
    return amount


SHEET_DATE_FORMATS = ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y")
SHEET_US_DATE = re.compile(r"([0-9]{1,2})/([0-9]{1,2})/([0-9]{4})")
# Dates are stored in the database as MM/DD/YYYY, the format purchase intake uses.
STORAGE_DATE_FORMAT = "%m/%d/%Y"


def parse_sheet_date(value) -> date | None:
    """A date as the Sheet shows it (or as stored), or None if unreadable."""

    text = str(value or "").strip()
    # The normal Sheet format dominates full-tab reads. Validate the calendar
    # date directly, keeping strptime for legacy and two-digit-year formats.
    match = SHEET_US_DATE.fullmatch(text)
    if match:
        month, day, year = match.groups()
        try:
            return date(int(year), int(month), int(day))
        except ValueError:
            return None
    for date_format in SHEET_DATE_FORMATS:
        try:
            return datetime.strptime(text, date_format).date()
        except ValueError:
            continue
    return None


def storage_date(day: date) -> str:
    return day.strftime(STORAGE_DATE_FORMAT)


def require_sheet_cost(value: str, label: str) -> Decimal:
    try:
        amount = parse_sheet_money(value)
    except ValueError as exc:
        raise ValueError(f"{label} {exc}") from None
    if amount is None:
        raise ValueError(f"{label} is blank")
    if amount <= 0:
        raise ValueError(f"{label} must be greater than $0")
    return amount


def sheet_value(row: list, one_based_column: int) -> str:
    index = one_based_column - 1
    if index >= len(row):
        return ""
    value = row[index]
    return "" if value is None else str(value).strip()
