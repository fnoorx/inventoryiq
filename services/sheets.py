import os
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime
from dotenv import load_dotenv
from gspread.utils import ValueRenderOption

try:
    from utils.sheets_api import get_sheet
except ModuleNotFoundError:
    import sys
    from pathlib import Path

    sys.path.append(str(Path(__file__).resolve().parent.parent))
    from utils.sheets_api import get_sheet

ROOT_DIR = os.path.dirname(os.path.dirname(__file__))
ENV_PATH = os.path.join(ROOT_DIR, ".env")
load_dotenv(ENV_PATH)

TABLE_GROWTH_ROWS = 5
INVENTORY_WORKSHEET_NAME = "Sales"
INVENTORY_ID_HEADER = "Inventory ID"

# Sheet columns are found by header, never by position. Each header is the
# database column in Title Case; matching ignores case and extra spaces.
SHEET_FIELD_HEADERS: dict[str, str] = {
    "location": "Location",
    "purchase_date": "Purchase Date",
    "sale_date": "Sale Date",
    "status": "Status",
    "platform": "Platform",
    "item_type": "Item Type",
    "style_code": "Style Code",
    "product_name": "Product Name",
    "size": "Size",
    "price_paid": "Price Paid",
    "total_cost": "Total Cost",
    "payout": "Payout",
    "profit": "Profit",
    "margin": "Margin",
    "notes": "Notes",
    "receipt_reference": "Receipt Reference",
    "inventory_id": INVENTORY_ID_HEADER,
    "floor_override": "Floor Override",
    # Bot-owned reference columns; reconcile never reads them back.
    "order_number": "Order Number",
    "stockx_listing_id": "StockX Listing ID",
    # Written by the repricer each run: the lowest ask it would list at.
    "min_ask": "Min Ask",
}
# New table rows copy these formulas, so growing the table must not clear them.
FORMULA_FIELDS = ("total_cost", "profit", "margin")
APPEND_REQUIRED_FIELDS = (
    "location",
    "purchase_date",
    "status",
    "item_type",
    "style_code",
    "product_name",
    "size",
    "price_paid",
    *FORMULA_FIELDS,
)


def normalize_header(value) -> str:
    return " ".join(str(value or "").split()).lower()


def sheet_write_text(field: str, value) -> str:
    """Format text sent to Sheets while preserving the original database value."""
    text = "" if value is None else str(value)
    return text.upper() if field == "product_name" else text


def resolve_sheet_columns(headers: list, required=()) -> dict[str, int]:
    """Map each known field present in ``headers`` to its 1-based column."""

    positions: dict[str, list[int]] = {}
    for index, value in enumerate(headers, start=1):
        positions.setdefault(normalize_header(value), []).append(index)
    columns: dict[str, int] = {}
    for field_name, header in SHEET_FIELD_HEADERS.items():
        matches = positions.get(normalize_header(header), [])
        if len(matches) > 1:
            raise ValueError(f"The Sheet contains more than one {header} column")
        if matches:
            columns[field_name] = matches[0]

    missing = [SHEET_FIELD_HEADERS[name] for name in required if name not in columns]
    if missing:
        raise ValueError(f"The Sheet is missing required column(s): {', '.join(missing)}")
    return columns


PURCHASE_TEXT_FIELDS = ("location", "purchase_date", "status", "item_type", "style_code", "product_name", "size")


def purchase_cells(columns, purchase):
    cells = {columns[field]: sheet_write_text(field, purchase[field]) for field in PURCHASE_TEXT_FIELDS}
    price = purchase["price_paid"]
    cells[columns["price_paid"]] = float(price)
    for field in ("sale_date", "platform", "receipt_reference"):
        if field in columns:
            cells[columns[field]] = purchase.get(field, "")
    if purchase["total_cost"] is not None:
        actual_total = Decimal(str(purchase["total_cost"]))
        if not actual_total.is_finite() or actual_total <= 0:
            raise ValueError("Total Cost must be a positive reviewed amount")
        normal_total = (Decimal(str(price)) * Decimal("1.13")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if actual_total != normal_total:
            # Preserve the usual 13% formula, and keep reviewed overrides exact.
            cells[columns["total_cost"]] = float(actual_total)
    return cells


def append_row(
    location: str,
    DOP,
    item_type: str,
    style_code: str,
    name: str,
    size,
    price_paid,
    sheet=None,
    inventory_id: str | None = None,
    receipt_reference: str = "",
    total_cost=None,
    status="Pending",
):
    try:
        if sheet is None:
            sheet_id = os.getenv("SHEET_ID")
            if not sheet_id:
                raise ValueError("SHEET_ID is missing from .env")
            sheet = get_sheet(sheet_id, INVENTORY_WORKSHEET_NAME)

        headers = sheet_header_values(sheet)
        required = (*APPEND_REQUIRED_FIELDS, "receipt_reference") if receipt_reference else APPEND_REQUIRED_FIELDS
        columns = resolve_sheet_columns(headers, required=required)
        expected = {"location": location, "purchase_date": DOP, "status": status, "item_type": item_type,
                    "style_code": style_code, "product_name": name, "size": size, "price_paid": price_paid,
                    "total_cost": total_cost, "receipt_reference": receipt_reference}
        cells = purchase_cells(columns, expected)
        formula_column_indexes = {columns[name] - 1 for name in FORMULA_FIELDS}

        inventory_id_column = None
        if inventory_id:
            if total_cost is None:
                expected["total_cost"] = (Decimal(str(price_paid)) * Decimal("1.13")).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP)
            inventory_id_column = ensure_inventory_id_column(sheet, headers)
            existing_row = find_inventory_id_row(sheet, inventory_id, inventory_id_column)
            if existing_row is not None:
                existing_row = verify_inventory_mirror(sheet, inventory_id, expected)
                return inventory_row_result(
                    location,
                    DOP,
                    item_type,
                    style_code,
                    name,
                    size,
                    price_paid,
                    existing_row,
                    inventory_id,
                )

        before_rows = sheet.get_all_values() if inventory_id else None
        table = find_inventory_table(sheet, required_columns=max(cells))
        if table:
            sheet_row = append_table_row(
                sheet,
                table,
                cells,
                location_column=columns["location"],
                formula_column_indexes=formula_column_indexes,
                inventory_id=inventory_id,
                inventory_id_column=inventory_id_column,
            )
        else:
            sheet_row = append_worksheet_row(
                sheet,
                cells,
                location_column=columns["location"],
                inventory_id=inventory_id,
                inventory_id_column=inventory_id_column,
            )
        if inventory_id:
            after_rows = sheet.get_all_values()
            sheet_row = verify_inventory_mirror(sheet, inventory_id, expected, rows=after_rows)
            verify_purchase_rows_unchanged(before_rows, after_rows, {sheet_row})
    except Exception as e:
        raise Exception(f"Failed to append row: {e}") from e

    return inventory_row_result(
        location,
        DOP,
        item_type,
        style_code,
        name,
        size,
        price_paid,
        sheet_row,
        inventory_id,
    )


def get_inventory_sheet():
    sheet_id = os.getenv("SHEET_ID")
    if not sheet_id:
        raise ValueError("SHEET_ID is missing from .env")
    return get_sheet(sheet_id, INVENTORY_WORKSHEET_NAME)


def verify_purchase_rows_unchanged(before, after, written_rows):
    def comparable(row):
        values = ["" if value is None else str(value) for value in row]
        while values and not values[-1]:
            values.pop()
        return values

    for index in range(max(len(before), len(after))):
        if index + 1 in written_rows:
            continue
        left = before[index] if index < len(before) else []
        right = after[index] if index < len(after) else []
        if comparable(left) != comparable(right):
            raise ValueError("Other Sheet rows changed during append; review the tab before retrying")


def append_inventory_batch(sheet, purchases, *, existing_only):
    """Mirror reviewed purchases with one values write. Existing IDs are verified, never updated."""
    before = sheet.get_all_values()
    columns = resolve_sheet_columns(before[0] if before else [], required=(*APPEND_REQUIRED_FIELDS, "inventory_id"))
    id_column = columns["inventory_id"]
    id_index = id_column - 1
    present = {str(row[id_index]).strip().upper() for row in before[1:] if len(row) > id_index}
    verified = {}
    new = {}
    for inventory_id, purchase in purchases.items():
        if inventory_id in present or inventory_id in existing_only:
            verified[inventory_id] = verify_inventory_mirror(sheet, inventory_id, purchase, rows=before)
        else:
            new[inventory_id] = purchase_cells(columns, purchase)
    if not new:
        return verified

    # Detect a table even if the Inventory ID header sits just beyond it.
    table = find_inventory_table(sheet, required_columns=max(columns[field] for field in APPEND_REQUIRED_FIELDS))
    last_column = max(id_column, max(max(cells) for cells in new.values()))
    if table:
        slots = batch_table_slots(sheet, table, columns, last_column, len(new))
    else:
        slots = range(len(before) + 1, len(before) + len(new) + 1)
        check_empty_sheet_rows(sheet, slots[0] - 1, slots[-1], last_column)
        ensure_worksheet_capacity(sheet, slots[-1])
        # Plain worksheets do not automatically extend a table's cost formula.
        for inventory_id, cells in new.items():
            cells[columns["total_cost"]] = float(purchases[inventory_id]["total_cost"])

    # Table expansion may add empty formulas, but must not touch any existing values.
    verify_purchase_rows_unchanged(before, sheet.get_all_values(), set())
    updates = [update for (inventory_id, cells), row in zip(new.items(), slots, strict=True)
               for update in inventory_row_updates(row, cells, inventory_id, id_column)]
    sheet.batch_update(updates)
    after = sheet.get_all_values()
    for inventory_id in new:
        verified[inventory_id] = verify_inventory_mirror(sheet, inventory_id, purchases[inventory_id], rows=after)
    if any(verified[inventory_id] != row for inventory_id, row in zip(new, slots, strict=True)):
        raise ValueError("Sheet rows moved during batch append; review the tab before retrying")
    verify_purchase_rows_unchanged(before, after, set(slots))
    return verified


def batch_table_slots(sheet, table, columns, last_column, count):
    """Reuse empty formula rows and extend the table once if more rows are needed."""
    bounds = table["range"]
    end = bounds["endRowIndex"]
    width = max(bounds["endColumnIndex"], last_column)
    rows = read_table_rows(sheet, 0, end, 0, width)
    formula_indexes = {columns[field] - 1 for field in FORMULA_FIELDS}
    total_index = columns["total_cost"] - 1
    spare = [(number, row) for number, row in available_table_rows(rows, 0, columns["location"] - 1)
             if len(row) > total_index and str(row[total_index]).startswith("=")
             and all(not str(value).strip() or index in formula_indexes for index, value in enumerate(row))]
    slots = [number for number, _ in spare[:count]]
    if len(spare) > count:
        return slots

    new_end = end + (count - len(slots)) + TABLE_GROWTH_ROWS
    check_empty_sheet_rows(sheet, end, new_end, width)
    template = spare[0][0] if spare else formula_template_row(rows, 0)
    template_values = rows[template - 1]
    if len(template_values) <= total_index or not str(template_values[total_index]).startswith("="):
        raise ValueError("No Total Cost formula was found for the inventory table")
    ensure_worksheet_capacity(sheet, new_end)
    requests = table_growth_requests(sheet.id, table, new_end, template, bool(spare), formula_indexes)
    sheet.spreadsheet.batch_update({"requests": requests})
    slots.extend(range(end + 1, end + (count - len(slots)) + 1))
    return slots


def check_empty_sheet_rows(sheet, start, end, width):
    existing_end = min(end, sheet.row_count)
    if existing_end > start:
        rows = read_table_rows(sheet, start, existing_end, 0, width)
        if any(cell is not None and str(cell).strip() for row in rows for cell in row):
            raise ValueError("The batch cannot be appended over occupied Sheet rows")


def inventory_row_result(
    location,
    DOP,
    item_type,
    style_code,
    name,
    size,
    price_paid,
    sheet_row,
    inventory_id=None,
) -> dict:
    return {
        "inventory_id": inventory_id,
        "location": location,
        "date_of_purchase": DOP,
        "item_type": item_type,
        "style_code": style_code,
        "name": name,
        "size": size,
        "price_paid": price_paid,
        "price": price_paid,
        "sheet_row": sheet_row,
    }


def find_inventory_table(sheet, required_columns: int) -> dict | None:
    metadata = sheet.spreadsheet.fetch_sheet_metadata(params={"includeGridData": "false"})
    sheet_metadata = next(
        (
            item
            for item in metadata.get("sheets", [])
            if item.get("properties", {}).get("sheetId") == sheet.id
        ),
        None,
    )
    if not sheet_metadata:
        return None

    for table in sheet_metadata.get("tables", []):
        table_range = table.get("range", {})
        if (
            table_range.get("startRowIndex", 0) == 0
            and table_range.get("startColumnIndex", 0) == 0
            and table_range.get("endColumnIndex", 0) >= required_columns
        ):
            return table
    return None


def append_table_row(
    sheet,
    table: dict,
    cells: dict[int, object],
    location_column: int,
    formula_column_indexes: set[int],
    inventory_id: str | None = None,
    inventory_id_column: int | None = None,
) -> int:
    table_range = table["range"]
    start_row_index = table_range.get("startRowIndex", 0)
    end_row_index = table_range["endRowIndex"]
    start_column_index = table_range.get("startColumnIndex", 0)
    end_column_index = table_range["endColumnIndex"]
    rows = read_table_rows(
        sheet,
        start_row_index=start_row_index,
        end_row_index=end_row_index,
        start_column_index=start_column_index,
        end_column_index=end_column_index,
    )
    available_rows = available_table_rows(
        rows,
        start_row_index,
        location_index=location_column - 1 - start_column_index,
    )
    target_row = available_rows[0][0] if available_rows else None

    if len(available_rows) <= 1:
        if target_row is None:
            target_row = end_row_index + 1
        new_end_row_index = end_row_index + TABLE_GROWTH_ROWS
        ensure_worksheet_capacity(sheet, new_end_row_index)
        blank_template_row = None
        reused_row_index = None
        if available_rows:
            if row_has_formula(available_rows[0][1]):
                blank_template_row = available_rows[0][0]
            else:
                # A reused row without formulas gets them on that one row only.
                reused_row_index = target_row - 1
        template_row = blank_template_row or formula_template_row(rows, start_row_index)
        requests = table_growth_requests(
            sheet_id=sheet.id,
            table=table,
            new_end_row_index=new_end_row_index,
            template_row=template_row,
            blank_template=blank_template_row is not None,
            reused_row_index=reused_row_index,
            formula_column_indexes=formula_column_indexes,
        )
        sheet.spreadsheet.batch_update({"requests": requests})

    write_inventory_row(
        sheet,
        target_row,
        cells,
        inventory_id=inventory_id,
        inventory_id_column=inventory_id_column,
    )
    return target_row


def read_table_rows(
    sheet,
    start_row_index: int,
    end_row_index: int,
    start_column_index: int,
    end_column_index: int,
) -> list[list]:
    range_name = (
        f"{column_letter(start_column_index + 1)}{start_row_index + 1}:"
        f"{column_letter(end_column_index)}{end_row_index}"
    )
    return sheet.get(
        range_name,
        value_render_option=ValueRenderOption.formula,
        maintain_size=True,
        pad_values=True,
    )


def available_table_rows(
    rows: list[list],
    start_row_index: int,
    location_index: int = 0,
) -> list[tuple[int, list]]:
    """Rows free for a new unit: blank Location and no other value either (only
    formulas). A row with data but no Location is someone's row, never reused."""
    # The first row in a Google Sheets table is its header.
    available = []
    for offset, row in enumerate(rows[1:], start=1):
        if len(row) > location_index and str(row[location_index]).strip():
            continue
        if any(str(value).strip() and not str(value).startswith("=") for value in row):
            continue
        available.append((start_row_index + offset + 1, row))
    return available


def row_has_formula(row: list) -> bool:
    return any(str(value).startswith("=") for value in row)


def formula_template_row(rows: list[list], start_row_index: int) -> int:
    formula_rows = [
        start_row_index + offset + 1
        for offset, row in enumerate(rows[1:], start=1)
        if row_has_formula(row)
    ]
    if not formula_rows:
        raise ValueError("No formula row was found in the inventory table")
    if len(formula_rows) > 1:
        return formula_rows[-2]
    return formula_rows[-1]


def table_growth_requests(
    sheet_id: int,
    table: dict,
    new_end_row_index: int,
    template_row: int,
    blank_template: bool,
    formula_column_indexes: set[int],
    reused_row_index: int | None = None,
) -> list[dict]:
    """Grow the table by new rows at its end. Only the new rows, and a reused row
    that lacks formulas (``reused_row_index``), are pasted into or cleared; rows in
    between are never touched (they hold units)."""
    table_range = table["range"]
    start_column_index = table_range.get("startColumnIndex", 0)
    end_column_index = table_range["endColumnIndex"]
    old_end_row_index = table_range["endRowIndex"]
    expanded_range = {
        "sheetId": sheet_id,
        "startRowIndex": table_range.get("startRowIndex", 0),
        "endRowIndex": new_end_row_index,
        "startColumnIndex": start_column_index,
        "endColumnIndex": end_column_index,
    }
    template_range = {
        "sheetId": sheet_id,
        "startRowIndex": template_row - 1,
        "endRowIndex": template_row,
        "startColumnIndex": start_column_index,
        "endColumnIndex": end_column_index,
    }
    new_rows_range = {
        "sheetId": sheet_id,
        "startRowIndex": old_end_row_index,
        "endRowIndex": new_end_row_index,
        "startColumnIndex": start_column_index,
        "endColumnIndex": end_column_index,
    }
    # The template may sit above the last data row; pasting from just below it
    # once overwrote that row (and its inventory ID) with a copy of the template.
    fill_ranges = [new_rows_range]
    if reused_row_index is not None and reused_row_index < old_end_row_index:
        fill_ranges.append({
            **new_rows_range,
            "startRowIndex": reused_row_index,
            "endRowIndex": reused_row_index + 1,
        })

    requests = [
        {
            "updateTable": {
                "table": {
                    "tableId": str(table["tableId"]),
                    "range": expanded_range,
                },
                "fields": "range",
            }
        },
    ]

    if blank_template:
        requests.extend(
            [
                copy_paste_request(template_range, new_rows_range, "PASTE_NORMAL"),
                copy_paste_request(
                    template_range,
                    new_rows_range,
                    "PASTE_DATA_VALIDATION",
                ),
            ]
        )
    else:
        for fill_range in fill_ranges:
            requests.extend(
                [
                    copy_paste_request(template_range, fill_range, "PASTE_FORMAT"),
                    copy_paste_request(template_range, fill_range, "PASTE_DATA_VALIDATION"),
                    copy_paste_request(template_range, fill_range, "PASTE_FORMULA"),
                ]
            )

    # PASTE_FORMULA also copies the template's plain values (location, ID...);
    # clear them from exactly the pasted rows: the new rows and a reused row.
    for fill_range in fill_ranges:
        requests.extend(
            clear_non_formula_values_requests(
                sheet_id=sheet_id,
                start_row_index=fill_range["startRowIndex"],
                end_row_index=fill_range["endRowIndex"],
                start_column_index=start_column_index,
                end_column_index=end_column_index,
                formula_column_indexes=formula_column_indexes,
            )
        )
    return requests


def copy_paste_request(source: dict, destination: dict, paste_type: str) -> dict:
    return {
        "copyPaste": {
            "source": source,
            "destination": destination,
            "pasteType": paste_type,
            "pasteOrientation": "NORMAL",
        }
    }


def clear_non_formula_values_requests(
    sheet_id: int,
    start_row_index: int,
    end_row_index: int,
    start_column_index: int,
    end_column_index: int,
    formula_column_indexes: set[int],
) -> list[dict]:
    requests = []
    segment_start = start_column_index
    formula_columns = sorted(
        column
        for column in formula_column_indexes
        if start_column_index <= column < end_column_index
    )

    for formula_column in formula_columns + [end_column_index]:
        if segment_start < formula_column:
            requests.append(
                clear_values_request(
                    sheet_id,
                    start_row_index,
                    end_row_index,
                    segment_start,
                    formula_column,
                )
            )
        segment_start = formula_column + 1
    return requests


def clear_values_request(
    sheet_id: int,
    start_row_index: int,
    end_row_index: int,
    start_column_index: int,
    end_column_index: int,
) -> dict:
    return {
        "repeatCell": {
            "range": {
                "sheetId": sheet_id,
                "startRowIndex": start_row_index,
                "endRowIndex": end_row_index,
                "startColumnIndex": start_column_index,
                "endColumnIndex": end_column_index,
            },
            "cell": {},
            "fields": "userEnteredValue",
        }
    }


def append_worksheet_row(
    sheet,
    cells: dict[int, object],
    location_column: int,
    inventory_id: str | None = None,
    inventory_id_column: int | None = None,
) -> int:
    next_row = len(sheet.col_values(location_column)) + 1
    ensure_worksheet_capacity(sheet, next_row)
    write_inventory_row(
        sheet,
        next_row,
        cells,
        inventory_id=inventory_id,
        inventory_id_column=inventory_id_column,
    )
    return next_row


def write_inventory_row(
    sheet,
    row_number: int,
    cells: dict[int, object],
    inventory_id: str | None = None,
    inventory_id_column: int | None = None,
) -> None:
    runs = contiguous_cell_runs(cells)
    if not inventory_id and len(runs) == 1:
        start_column, values = runs[0]
        sheet.update([values], f"{column_letter(start_column)}{row_number}")
        return
    sheet.batch_update(inventory_row_updates(row_number, cells, inventory_id, inventory_id_column))


def inventory_row_updates(row_number, cells, inventory_id, inventory_id_column):
    if inventory_id and inventory_id_column is None:
        raise ValueError("Inventory ID column is required")

    # A single Sheets values batch keeps the operational cells and permanent ID
    # together without writing across (or replacing) intervening formula cells.
    updates = [
        {
            "range": (
                f"{column_letter(start_column)}{row_number}:"
                f"{column_letter(start_column + len(values) - 1)}{row_number}"
            ),
            "values": [values],
        }
        for start_column, values in contiguous_cell_runs(cells)
    ]
    if inventory_id:
        updates.append(
            {
                "range": f"{column_letter(inventory_id_column)}{row_number}",
                "values": [[inventory_id]],
            }
        )
    return updates


def contiguous_cell_runs(cells: dict[int, object]) -> list[tuple[int, list]]:
    """Group {column: value} into adjacent-column runs so gaps stay untouched."""

    runs: list[tuple[int, list]] = []
    for column in sorted(cells):
        if runs and runs[-1][0] + len(runs[-1][1]) == column:
            runs[-1][1].append(cells[column])
        else:
            runs.append((column, [cells[column]]))
    return runs


def ensure_inventory_id_column(sheet, headers: list | None = None) -> int:
    if headers is None:
        headers = sheet_header_values(sheet)
    existing_column = inventory_id_column_from_headers(headers)
    if existing_column is not None:
        return existing_column

    column_number = max(len(headers), inventory_table_width(sheet), 1) + 1
    ensure_worksheet_column_capacity(sheet, column_number)
    sheet.update([[INVENTORY_ID_HEADER]], f"{column_letter(column_number)}1")
    return column_number


def inventory_id_column_from_headers(headers: list) -> int | None:
    matches = [
        index
        for index, value in enumerate(headers, start=1)
        if str(value).strip().lower() == INVENTORY_ID_HEADER.lower()
    ]
    if len(matches) > 1:
        raise ValueError("The Sheet contains more than one Inventory ID column")
    return matches[0] if matches else None


def sheet_header_values(sheet) -> list:
    if hasattr(sheet, "row_values"):
        return list(sheet.row_values(1))
    if hasattr(sheet, "get_all_values"):
        rows = sheet.get_all_values()
    else:
        rows = sheet.get("1:1")
    return list(rows[0]) if rows else []


def inventory_table_width(sheet) -> int:
    try:
        metadata = sheet.spreadsheet.fetch_sheet_metadata(params={"includeGridData": "false"})
    except (AttributeError, KeyError):
        return 0

    widths = []
    for item in metadata.get("sheets", []):
        if item.get("properties", {}).get("sheetId") != sheet.id:
            continue
        for table in item.get("tables", []):
            table_range = table.get("range", {})
            if table_range.get("startRowIndex", 0) == 0:
                widths.append(table_range.get("endColumnIndex", 0))
    return max(widths, default=0)


def find_inventory_id_row(
    sheet,
    inventory_id: str,
    inventory_id_column: int | None = None,
) -> int | None:
    column_number = inventory_id_column or ensure_inventory_id_column(sheet)
    values = sheet.col_values(column_number)
    target = str(inventory_id).strip().upper()
    matches = [row_number for row_number, value in enumerate(values, start=1)
               if row_number > 1 and str(value).strip().upper() == target]
    if len(matches) > 1:
        raise ValueError(f"Duplicate inventory ID {target}; reconcile it before retrying")
    return matches[0] if matches else None


def verify_inventory_mirror(sheet, inventory_id: str, expected: dict, *, rows=None) -> int:
    """Read the current row by unique ID and verify every purchase field."""
    if rows is None:
        rows = sheet.get_all_values()
    required = tuple(name for name in expected if name != "receipt_reference") + ("inventory_id",)
    columns = resolve_sheet_columns(rows[0] if rows else [], required=required)
    target = str(inventory_id).strip().upper()
    def value(row, name):
        index = columns[name] - 1
        return str(row[index] or "").strip() if index < len(row) else ""
    matches = [(number, row) for number, row in enumerate(rows[1:], 2)
               if value(row, "inventory_id").upper() == target]
    if len(matches) != 1:
        raise ValueError(f"Inventory ID {target} is missing or duplicated; reconcile it before retrying")
    number, row = matches[0]
    for name, wanted in expected.items():
        if name not in columns:
            if name == "receipt_reference" and not wanted:
                continue
            raise ValueError(f"Missing {SHEET_FIELD_HEADERS[name]} column")
        actual = value(row, name)
        if name in ("price_paid", "total_cost"):
            try:
                a = Decimal("".join(actual.replace("$", "").replace(",", "").split()))
                b = Decimal(str(wanted))
                equal = a.is_finite() and b.is_finite() and a > 0 and b > 0 and a == b
            except Exception:
                equal = False
        elif name == "purchase_date":
            def date_value(text):
                for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y"):
                    try:
                        return datetime.strptime(str(text).strip(), fmt).date()
                    except ValueError:
                        pass
                return str(text).strip()
            equal = date_value(actual) == date_value(wanted)
        elif name == "product_name":
            # Older mirrors can still have the original name casing.
            equal = sheet_write_text(name, actual) == sheet_write_text(name, wanted).strip()
        else:
            equal = actual == str(wanted or "").strip()
        if not equal:
            raise ValueError(f"Inventory ID {target} has a different or missing {SHEET_FIELD_HEADERS[name]}; reconcile it before retrying")
    return number


def write_inventory_id(sheet, row_number: int, column_number: int, inventory_id: str) -> None:
    sheet.update(
        [[str(inventory_id).strip().upper()]],
        f"{column_letter(column_number)}{row_number}",
    )


def write_inventory_ids_batch(
    sheet,
    column_number: int,
    assignments: list[tuple[int, str]],
) -> None:
    """Write multiple permanent IDs in one Sheets API request."""
    if not assignments:
        return
    column = column_letter(column_number)
    sheet.batch_update(
        [
            {
                "range": f"{column}{row_number}",
                "values": [[str(inventory_id).strip().upper()]],
            }
            for row_number, inventory_id in assignments
        ]
    )


def write_column_cells(
    sheet,
    column_number: int,
    assignments: list[tuple[int, object]],
) -> None:
    """Write several cells of one column in a single Sheets API request."""
    if not assignments:
        return
    column = column_letter(column_number)
    sheet.batch_update(
        [
            {"range": f"{column}{row_number}", "values": [[value]]}
            for row_number, value in assignments
        ]
    )


def ensure_worksheet_capacity(sheet, required_rows: int) -> None:
    if required_rows > sheet.row_count:
        sheet.add_rows(max(TABLE_GROWTH_ROWS, required_rows - sheet.row_count))


def ensure_worksheet_column_capacity(sheet, required_columns: int) -> None:
    current_columns = getattr(sheet, "col_count", required_columns)
    if required_columns > current_columns:
        sheet.add_cols(required_columns - current_columns)


def column_letter(column_number: int) -> str:
    letters = []
    while column_number:
        column_number, remainder = divmod(column_number - 1, 26)
        letters.append(chr(65 + remainder))
    return "".join(reversed(letters))

if __name__ == "__main__":
    try:
        result = append_row("S1", "4/1/2026", "Footwear", "XXXXXX-001", "SAMPLE SHOE", "10", 55)
        print("Google Sheets test append succeeded")
        print(result)
    except Exception as e:
        print(f"Google Sheets test append failed: {e}")
