from decimal import Decimal, ROUND_HALF_UP

import pytest

from services.sheets import append_inventory_batch, append_row, resolve_sheet_columns
from tests.services.test_inventory_identity import FakeInventorySheet


# Standard headers plus an unrecognized column (where ORIGN. PRICE was), spacing included.
LIVE_HEADERS = [
    "Location", "Purchase Date", "Sale Date", "Status", "Platform", "Item Type", "Style Code",
    "Product Name", "Size", " Extra Column ", " Price Paid ", " Total Cost ", " Payout ",
    " Profit ", " Margin ", " Notes ",
]
# The agreed standard headers, with Original Price removed.
STANDARD_HEADERS = [
    "Location", "Purchase Date", "Sale Date", "Status", "Platform", "Item Type", "Style Code",
    "Product Name", "Size", "Price Paid", "Total Cost", "Payout", "Profit", "Margin", "Notes",
]


class FakeSpreadsheet:
    def __init__(self, sheet_id=123, tables=None):
        self.sheet_id = sheet_id
        self.tables = tables or []
        self.batch_updates = []

    def fetch_sheet_metadata(self, params=None):
        assert params == {"includeGridData": "false"}
        return {
            "sheets": [
                {
                    "properties": {"sheetId": self.sheet_id},
                    "tables": self.tables,
                }
            ]
        }

    def batch_update(self, body):
        self.batch_updates.append(body)


class FakeSheet:
    def __init__(self, rows, tables=None, row_count=10):
        self.id = 123
        self.rows = rows
        self.row_count = row_count
        self.spreadsheet = FakeSpreadsheet(sheet_id=self.id, tables=tables)
        self.added_rows = []
        self.updates = []
        self.batch_value_updates = []

    def get(
        self,
        range_name,
        value_render_option=None,
        maintain_size=False,
        pad_values=False,
    ):
        assert maintain_size is True
        assert pad_values is True
        return self.rows

    def row_values(self, row_number):
        return list(self.rows[row_number - 1])

    def col_values(self, column):
        assert column == 1
        return [row[0] for row in self.rows if row and row[0]]

    def add_rows(self, count):
        self.added_rows.append(count)
        self.row_count += count

    def update(self, values, range_name):
        self.updates.append((range_name, values))

    def batch_update(self, updates):
        self.batch_value_updates.append(updates)


def formula_row(location="S1"):
    """A data row in the live 15-column standard layout."""
    return [
        location,
        "07/10/2026",
        "",
        "Pending",
        "",
        "Footwear",
        "ZZ0001-903",
        "Brand Shoe",
        "10",
        180,
        '=IF(J2="","",J2*1.13)',
        "",
        '=IF(L2="","",L2-K2)',
        '=IF(L2="","",M2/L2)',
        "",
    ]


def buffer_row():
    """A blank buffer row as the live Sheet has them: formulas only."""
    return ["" if not str(value).startswith("=") else value for value in formula_row(location="")]


def test_append_row_expands_full_table_by_five_and_copies_format_and_formulas():
    tables = [
        {
            "tableId": "1000000001",
            "range": {
                "startRowIndex": 0,
                "endRowIndex": 2,
                "startColumnIndex": 0,
                "endColumnIndex": 15,
            },
        }
    ]
    sheet = FakeSheet(
        rows=[STANDARD_HEADERS, formula_row()],
        tables=tables,
        row_count=2,
    )

    append_row("S1", "07/10/2026", "Footwear", "ZZ0001-903", "Brand Shoe", "10", 180, sheet=sheet)

    requests = sheet.spreadsheet.batch_updates[0]["requests"]
    assert requests[0] == {
        "updateTable": {
            "table": {
                "tableId": "1000000001",
                "range": {
                    "sheetId": 123,
                    "startRowIndex": 0,
                    "endRowIndex": 7,
                    "startColumnIndex": 0,
                    "endColumnIndex": 15,
                },
            },
            "fields": "range",
        }
    }
    assert [request["copyPaste"]["pasteType"] for request in requests[1:4]] == [
        "PASTE_FORMAT",
        "PASTE_DATA_VALIDATION",
        "PASTE_FORMULA",
    ]
    assert requests[1]["copyPaste"]["destination"]["startRowIndex"] == 2
    assert requests[1]["copyPaste"]["destination"]["endRowIndex"] == 7
    assert requests[3]["copyPaste"]["source"]["startRowIndex"] == 1
    assert requests[3]["copyPaste"]["destination"]["startRowIndex"] == 2
    assert requests[3]["copyPaste"]["destination"]["endRowIndex"] == 7
    # Total Cost, Profit and Margin (0-based 10, 12, 13) keep their formulas.
    assert [request["repeatCell"]["range"]["startColumnIndex"] for request in requests[4:]] == [
        0,
        11,
        14,
    ]
    assert [request["repeatCell"]["range"]["endColumnIndex"] for request in requests[4:]] == [
        10,
        12,
        15,
    ]
    assert sheet.added_rows == [5]
    assert sheet.updates[0][0] == "A3"
    assert sheet.updates[0][1][0][9] == 180.0


def test_growing_a_full_table_never_pastes_over_the_last_data_row():
    # Regression: with two or more data rows the template is the second-to-last
    # row, and formulas were pasted from the row below it: the last data row,
    # which then got the template's values and inventory ID.
    tables = [
        {
            "tableId": "1000000001",
            "range": {"startRowIndex": 0, "endRowIndex": 4, "startColumnIndex": 0, "endColumnIndex": 15},
        }
    ]
    sheet = FakeSheet(
        rows=[STANDARD_HEADERS, formula_row(), formula_row(), formula_row()],
        tables=tables,
        row_count=4,
    )

    append_row("S1", "07/10/2026", "Footwear", "ZZ0001-903", "Brand Shoe", "10", 180, sheet=sheet)

    requests = sheet.spreadsheet.batch_updates[0]["requests"]
    pastes = [r["copyPaste"] for r in requests if "copyPaste" in r]
    assert pastes[0]["source"]["startRowIndex"] == 2  # template: second-to-last data row
    # Every paste and clear starts at the first new row (0-based 4 = row 5).
    assert {paste["destination"]["startRowIndex"] for paste in pastes} == {4}
    assert {r["repeatCell"]["range"]["startRowIndex"] for r in requests if "repeatCell" in r} == {4}
    assert sheet.updates[0][0] == "A5"


def test_append_row_grows_before_consuming_last_blank_buffer_row():
    tables = [
        {
            "tableId": "1000000001",
            "range": {
                "startRowIndex": 0,
                "endRowIndex": 3,
                "startColumnIndex": 0,
                "endColumnIndex": 15,
            },
        }
    ]
    sheet = FakeSheet(
        rows=[STANDARD_HEADERS, formula_row(), buffer_row()],
        tables=tables,
        row_count=3,
    )

    append_row("WH", "07/10/2026", "Footwear", "ZZ0001-903", "Brand Shoe", "10", 180, sheet=sheet)

    requests = sheet.spreadsheet.batch_updates[0]["requests"]
    assert requests[0]["updateTable"]["table"]["range"]["endRowIndex"] == 8
    assert requests[1]["copyPaste"]["pasteType"] == "PASTE_NORMAL"
    assert requests[1]["copyPaste"]["source"]["startRowIndex"] == 2
    assert requests[1]["copyPaste"]["destination"]["startRowIndex"] == 3
    assert requests[1]["copyPaste"]["destination"]["endRowIndex"] == 8
    assert sheet.updates[0][0] == "A3"


def test_append_row_uses_first_buffer_when_more_than_one_blank_row_remains():
    tables = [
        {
            "tableId": "1000000001",
            "range": {
                "startRowIndex": 0,
                "endRowIndex": 4,
                "startColumnIndex": 0,
                "endColumnIndex": 15,
            },
        }
    ]
    sheet = FakeSheet(
        rows=[
            STANDARD_HEADERS,
            formula_row(),
            buffer_row(),
            buffer_row(),
        ],
        tables=tables,
        row_count=4,
    )

    append_row("WH", "07/10/2026", "Footwear", "ZZ0001-903", "Brand Shoe", "10", 180, sheet=sheet)

    assert sheet.spreadsheet.batch_updates == []
    assert sheet.updates[0][0] == "A3"


def test_append_row_grows_plain_worksheet_before_writing():
    sheet = FakeSheet(
        rows=[STANDARD_HEADERS, ["S1"], ["WH"]],
        tables=[],
        row_count=3,
    )

    append_row("ST", "07/10/2026", "Footwear", "ZZ0001-903", "Brand Shoe", "10", 180, sheet=sheet)

    assert sheet.added_rows == [5]
    assert sheet.updates[0][0] == "A4"
    assert sheet.updates[0][1][0][9] == 180.0


def test_columns_follow_headers_and_unknown_columns_are_ignored():
    with_extra = resolve_sheet_columns(LIVE_HEADERS)
    standard = resolve_sheet_columns(STANDARD_HEADERS)

    assert with_extra["total_cost"] == 12 and with_extra["price_paid"] == 11
    assert standard["total_cost"] == 11 and standard["price_paid"] == 10
    assert set(with_extra) == set(standard)


def test_pre_standardization_header_names_are_no_longer_accepted():
    legacy = ["Location", "DOP", "DOS", "STATUS", "TYPE", "ITEM", " TOTAL ", "ORIGN. PRICE"]

    columns = resolve_sheet_columns(legacy)

    assert set(columns) == {"location", "status"}
    with pytest.raises(ValueError, match="Purchase Date, Sale Date, Item Type"):
        resolve_sheet_columns(legacy, required=("purchase_date", "sale_date", "item_type"))


def test_resolve_sheet_columns_rejects_missing_and_duplicate_headers():
    with pytest.raises(ValueError, match=r"missing required column\(s\): Total Cost"):
        resolve_sheet_columns(["Location", "Price Paid"], required=("total_cost",))
    with pytest.raises(ValueError, match="more than one Total Cost column"):
        resolve_sheet_columns(["Total Cost", " total  cost "])


def test_append_row_writes_the_standard_layout_in_one_range():
    tables = [
        {
            "tableId": "1000000001",
            "range": {
                "startRowIndex": 0,
                "endRowIndex": 2,
                "startColumnIndex": 0,
                "endColumnIndex": 15,
            },
        }
    ]
    sheet = FakeSheet(rows=[STANDARD_HEADERS, formula_row()], tables=tables, row_count=2)

    append_row("S1", "07/10/2026", "Footwear", "ZZ0001-903", "Brand Shoe", "10", 180, sheet=sheet)

    assert sheet.updates == [
        (
            "A3",
            [["S1", "07/10/2026", "", "Pending", "", "Footwear", "ZZ0001-903", "BRAND SHOE", "10", 180.0]],
        )
    ]
    requests = sheet.spreadsheet.batch_updates[0]["requests"]
    # Total Cost, Profit and Margin (0-based 10, 12, 13) keep their formulas.
    assert [
        (request["repeatCell"]["range"]["startColumnIndex"], request["repeatCell"]["range"]["endColumnIndex"])
        for request in requests[4:]
    ] == [(0, 10), (11, 12), (14, 15)]


def test_append_row_refuses_a_sheet_missing_a_required_header():
    headers = [header for header in LIVE_HEADERS if header.strip() != "Total Cost"]
    sheet = FakeSheet(rows=[headers, ["S1"]], tables=[], row_count=3)

    with pytest.raises(Exception, match="Total Cost"):
        append_row("ST", "07/10/2026", "Footwear", "ZZ0001-903", "Brand Shoe", "10", 180, sheet=sheet)

    assert sheet.updates == []


def test_append_row_leaves_an_unrecognized_column_untouched():
    sheet = FakeSheet(rows=[LIVE_HEADERS, ["S1"]], tables=[], row_count=10)

    append_row("ST", "07/10/2026", "Footwear", "ZZ0001-903", "Brand Shoe", "10", 180, sheet=sheet)

    assert sheet.updates == []
    assert [update["range"] for update in sheet.batch_value_updates[0]] == ["A3:I3", "K3:K3"]
    assert sheet.batch_value_updates[0][1]["values"] == [[180.0]]


def apply_growth(rows, requests):
    """Apply copyPaste and clear requests to a copy of the rows (0-based indexes)."""
    rows = [list(row) for row in rows]
    for request in requests:
        if "copyPaste" in request:
            paste = request["copyPaste"]
            if paste["pasteType"] not in ("PASTE_NORMAL", "PASTE_FORMULA"):
                continue
            template = rows[paste["source"]["startRowIndex"]]
            destination = paste["destination"]
            for index in range(destination["startRowIndex"], destination["endRowIndex"]):
                while len(rows) <= index:
                    rows.append([""] * len(template))
                rows[index] = list(template)
        elif "repeatCell" in request:
            cells = request["repeatCell"]["range"]
            for index in range(cells["startRowIndex"], cells["endRowIndex"]):
                for column in range(cells["startColumnIndex"], cells["endColumnIndex"]):
                    rows[index][column] = ""
    return rows


def test_batch_grows_table_once_and_preserves_existing_rows_and_formulas():
    class FormulaSheet(FakeInventorySheet):
        def get_all_values(self):
            rows = super().get_all_values()
            for row in rows[1:]:
                if str(row[10]).startswith("="):
                    row[10] = str((Decimal(str(row[9])) * Decimal("1.13")).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP)) if row[9] else ""
                for column in (12, 13):
                    if str(row[column]).startswith("="):
                        row[column] = ""
            return rows

    prior = formula_row() + ["INV-000001"]
    prior[14] = "Keep this note"
    following = formula_row() + ["INV-000002"]
    bounds = {"startRowIndex": 0, "endRowIndex": 4, "startColumnIndex": 0, "endColumnIndex": 16}
    sheet = FormulaSheet([STANDARD_HEADERS + ["Inventory ID"], prior, buffer_row() + [""], following],
                         tables=[{"tableId": "table", "range": bounds}])
    growth = []

    def grow(body):
        growth.append(body)
        sheet.rows = apply_growth(sheet.rows, body["requests"])
        bounds["endRowIndex"] = body["requests"][0]["updateTable"]["table"]["range"]["endRowIndex"]

    sheet.spreadsheet.batch_update = grow
    purchases = {f"INV-{number:06d}": {"location": "Shop", "purchase_date": "12/04/2026",
                "status": "Inventory", "item_type": "Footwear", "style_code": "SYN-99",
                "product_name": "Synthetic shoe", "size": "10", "price_paid": "100.00",
                "total_cost": "105.00" if number == 4 else "113.00", "receipt_reference": ""}
                for number in range(3, 103)}
    written = append_inventory_batch(sheet, purchases, existing_only=set())

    assert len(written) == 100 and written["INV-000003"] == 3 and written["INV-000004"] == 5
    assert len(growth) == len(sheet.batch_updates) == 1
    assert sheet.rows[1] == prior and sheet.rows[3] == following
    assert sheet.rows[2][7] == "SYNTHETIC SHOE" and sheet.rows[2][10].startswith("=")
    assert sheet.rows[4][10] == 105.0 and sheet.rows[4][12].startswith("=")
    current = [row[:] for row in sheet.rows]
    assert append_inventory_batch(sheet, purchases, existing_only=set()) == written
    assert sheet.rows == current and len(growth) == len(sheet.batch_updates) == 1

    # A zero outside the table is a real value, even when other cells are blank.
    occupied = FormulaSheet([STANDARD_HEADERS + ["Inventory ID"], prior, buffer_row() + [""],
                             following, [0] + [""] * 15], tables=[{
        "tableId": "table", "range": {**bounds, "endRowIndex": 4},
    }])
    before = [row[:] for row in occupied.rows]
    with pytest.raises(ValueError, match="occupied Sheet rows"):
        append_inventory_batch(occupied, purchases, existing_only=set())
    assert occupied.rows == before and not occupied.batch_updates


def unit_row(style):
    row = formula_row()
    row[6] = style
    return row


@pytest.mark.parametrize("free_row", [buffer_row(), [""] * 15])
def test_a_single_free_row_above_units_never_disturbs_the_units_below_it(free_row):
    """Regression: a blank row 3 above units on rows 4-5 used to have the units
    pasted over and cleared, inventory IDs included."""
    rows = [STANDARD_HEADERS, unit_row("AAA-001"), free_row, unit_row("BBB-002"), unit_row("CCC-003")]
    tables = [{"tableId": "t", "range": {"startRowIndex": 0, "endRowIndex": 5, "startColumnIndex": 0, "endColumnIndex": 15}}]
    sheet = FakeSheet(rows=[list(row) for row in rows], tables=tables, row_count=5)

    append_row("WH", "07/10/2026", "Footwear", "ZZ0001-903", "Brand Shoe", "10", 180, sheet=sheet)

    requests = sheet.spreadsheet.batch_updates[0]["requests"]
    after = apply_growth(rows, requests)
    assert after[3] == rows[3] and after[4] == rows[4]
    assert after[1] == rows[1]
    assert sheet.updates[0][0] == "A3"
    # The new rows are formula-only buffers.
    assert all(cell == "" or str(cell).startswith("=") for row in after[5:10] for cell in row)
    touched = set()
    for request in requests:
        target = request.get("copyPaste", {}).get("destination") or request.get("repeatCell", {}).get("range")
        if target:
            touched.update(range(target["startRowIndex"], target["endRowIndex"]))
    assert not touched & {1, 3, 4}


def test_a_row_with_data_but_no_location_is_never_reused():
    stray = formula_row(location="")
    rows = [STANDARD_HEADERS, formula_row(), stray, buffer_row(), buffer_row()]
    tables = [{"tableId": "t", "range": {"startRowIndex": 0, "endRowIndex": 5, "startColumnIndex": 0, "endColumnIndex": 15}}]
    sheet = FakeSheet(rows=rows, tables=tables, row_count=5)

    append_row("WH", "07/10/2026", "Footwear", "ZZ0001-903", "Brand Shoe", "10", 180, sheet=sheet)

    assert sheet.spreadsheet.batch_updates == []
    assert sheet.updates[0][0] == "A4"
