from decimal import Decimal, ROUND_HALF_UP
import sqlite3

import pytest
from sqlalchemy import event

from services import database_schema
from services.inventory_repository import (
    InventoryRepository,
    InventoryUnitInput,
    SYNCED,
    SYNC_FAILED,
    calculate_total_cost,
    resolve_database_path,
)
from services.inventory_service import (
    backfill_inventory_ids,
    create_inventory_unit,
    inventory_input_from_sheet_row,
    parse_sheet_money,
    require_sheet_cost,
    retry_inventory_sheet_sync,
)
from services.sheets import ensure_inventory_id_column, resolve_sheet_columns


class FakeSpreadsheet:
    def __init__(self, sheet_id=123, tables=None):
        self.sheet_id = sheet_id
        self.tables = tables or []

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


class FakeInventorySheet:
    def __init__(self, rows, tables=None):
        self.id = 123
        self.rows = [list(row) for row in rows]
        self.row_count = max(len(self.rows), 20)
        self.col_count = max((len(row) for row in self.rows), default=1)
        self.spreadsheet = FakeSpreadsheet(self.id, tables=tables)
        self.updates = []
        self.batch_updates = []
        self.fail_batch_before_apply = False
        self.fail_batch_after_apply = False
        self.fail_next_data_cell_update = False
        self.formula_inventory_ids = set()

    def row_values(self, row_number):
        return list(self.rows[row_number - 1]) if row_number <= len(self.rows) else []

    def get_all_values(self):
        rows = [list(row) for row in self.rows]
        columns = resolve_sheet_columns(rows[0]) if rows else {}
        if not {"inventory_id", "price_paid", "total_cost"} <= columns.keys():
            return rows
        ident, price, total = (columns[name] - 1 for name in ("inventory_id", "price_paid", "total_cost"))
        for row in rows[1:]:
            if len(row) > max(ident, price, total) and row[ident] in self.formula_inventory_ids and row[price] and not row[total]:
                row[total] = str((Decimal(str(row[price])) * Decimal("1.13")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        return rows

    def get(self, range_name, **_options):
        first, last = range_name.split(":")
        start_row, start_column = parse_a1_cell(first)
        end_row, end_column = parse_a1_cell(last)
        return [row[start_column - 1:end_column] for row in self.rows[start_row - 1:end_row]]

    def col_values(self, column_number):
        values = [
            row[column_number - 1] if column_number <= len(row) else ""
            for row in self.rows
        ]
        while values and values[-1] == "":
            values.pop()
        return values

    def update(self, values, range_name):
        row_number, _ = parse_a1_cell(range_name)
        if row_number > 1 and self.fail_next_data_cell_update:
            self.fail_next_data_cell_update = False
            raise RuntimeError("simulated Sheet cell failure")
        self.updates.append((range_name, values))
        apply_range(self.rows, range_name, values)

    def batch_update(self, updates):
        if self.fail_batch_before_apply:
            raise RuntimeError("simulated Sheet batch failure")
        copied_rows = [list(row) for row in self.rows]
        for update in updates:
            apply_range(copied_rows, update["range"], update["values"])
        self.rows = copied_rows
        columns = resolve_sheet_columns(self.rows[0]) if self.rows else {}
        if {"inventory_id", "price_paid", "total_cost"} <= columns.keys():
            touched = {}
            for update in updates:
                start_row, start_column = parse_a1_cell(update["range"])
                for offset, values in enumerate(update["values"]):
                    touched.setdefault(start_row + offset, set()).update(range(start_column, start_column + len(values)))
            for row_number, changed in touched.items():
                row = self.rows[row_number - 1]
                id_index = columns["inventory_id"] - 1
                ident = row[id_index] if len(row) > id_index else ""
                if not ident:
                    continue
                if columns["total_cost"] in changed:
                    self.formula_inventory_ids.discard(ident)
                elif columns["price_paid"] in changed:
                    self.formula_inventory_ids.add(ident)
        self.batch_updates.append(updates)
        if self.fail_batch_after_apply:
            self.fail_batch_after_apply = False
            raise RuntimeError("simulated ambiguous Sheet response")

    def add_rows(self, count):
        self.row_count += count

    def add_cols(self, count):
        self.col_count += count


def parse_a1_cell(value):
    start = value.split(":", 1)[0]
    letters = "".join(character for character in start if character.isalpha())
    digits = "".join(character for character in start if character.isdigit())
    column = 0
    for character in letters:
        column = column * 26 + ord(character.upper()) - 64
    return int(digits), column


def apply_range(rows, range_name, values):
    start_row, start_column = parse_a1_cell(range_name)
    for row_offset, values_row in enumerate(values):
        row_number = start_row + row_offset
        while len(rows) < row_number:
            rows.append([])
        row = rows[row_number - 1]
        required_columns = start_column - 1 + len(values_row)
        while len(row) < required_columns:
            row.append("")
        for column_offset, value in enumerate(values_row):
            row[start_column - 1 + column_offset] = value


def sample_input(name="BRAND TEST SHOE"):
    return InventoryUnitInput(
        location="S1",
        purchase_date="03/15/2019",
        item_type="Footwear",
        style_code="ZZ0001-903",
        product_name=name,
        size="10",
        cost=80.0,
        source_identifier="040000000051",
        stockx_product_id="product-1",
        stockx_variant_id="variant-1",
    )


@pytest.mark.parametrize("value", ["", " -", "$ -   ", "–", "—"])
def test_sheet_accounting_dashes_are_missing_not_zero(value):
    assert parse_sheet_money(value) is None
    with pytest.raises(ValueError, match="Total Cost is blank"):
        require_sheet_cost(value, "Total Cost")


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"price_paid": 0}, "Price paid must be greater"),
        ({"price_paid": -1}, "Price paid must be greater"),
        ({"price_paid": 100, "total_cost": 0}, "Total cost must be greater"),
        ({"cost": 0}, "Price paid must be greater"),
    ],
)
def test_inventory_unit_input_rejects_zero_cost_from_every_caller(values, message):
    with pytest.raises(ValueError, match=message):
        InventoryUnitInput(
            location="S1",
            purchase_date="03/15/2019",
            item_type="Footwear",
            style_code="ZZ0001-903",
            product_name="BRAND TEST SHOE",
            size="10",
            **values,
        )


@pytest.mark.parametrize("value", ["$0.00", "0", "-5"])
def test_zero_or_negative_cost_is_rejected(value):
    with pytest.raises(ValueError, match=r"must be greater than \$0"):
        require_sheet_cost(value, "Total Cost")


def test_unparseable_cost_is_rejected():
    with pytest.raises(ValueError, match="Price Paid 'abc' is not a number"):
        require_sheet_cost("abc", "Price Paid")


def test_sheet_money_parses_formatted_currency_exactly():
    assert parse_sheet_money(" $ 1,203.40 ") == Decimal("1203.40")


def test_sheet_row_keeps_price_paid_subtotal_separate_from_total():
    row = inventory_row()
    row[10] = "100.00"
    row[11] = "119.75"

    values = inventory_input_from_sheet_row(row, resolve_sheet_columns(inventory_header()))

    assert values.price_paid == 100.0
    assert values.total_cost == 119.75


def inventory_header(with_id=False):
    # Standard headers plus an unrecognized column (where ORIGN. PRICE was), spacing included.
    header = [
        "Location",
        "Purchase Date",
        "Sale Date",
        "Status",
        "Platform",
        "Item Type",
        "Style Code",
        "Product Name",
        "Size",
        " Extra Column ",
        " Price Paid ",
        " Total Cost ",
        " Payout ",
        " Profit ",
        " Margin ",
        " NOTES ",
    ]
    if with_id:
        header.append("Inventory ID")
    return header


def inventory_row(inventory_id=""):
    return [
        "S1",
        "03/15/2019",
        "",
        "Pending",
        "",
        "Footwear",
        "ZZ0001-903",
        "BRAND TEST SHOE",
        "10",
        "",
        "80",
        # get_all_values returns the formatted result of the Total formula.
        " $90.40 ",
        "",
        '=IF(M2="","",M2-L2)',
        '=IF(M2="","",N2/M2)',
        "",
        inventory_id,
    ]


def test_repository_allocates_separate_non_reused_ids_and_is_idempotent(tmp_path):
    database_path = tmp_path / "inventory.db"
    repository = InventoryRepository(database_path)

    first, first_created = repository.create_unit(sample_input(), source_message_id="100")
    duplicate_message, duplicate_created = repository.create_unit(
        sample_input(), source_message_id="100"
    )
    identical_unit, identical_created = repository.create_unit(
        sample_input(), source_message_id="101"
    )

    assert (first.inventory_id, first_created) == ("INV-000001", True)
    assert (duplicate_message.inventory_id, duplicate_created) == ("INV-000001", False)
    assert (identical_unit.inventory_id, identical_created) == ("INV-000002", True)

    with sqlite3.connect(database_path) as connection:
        with pytest.raises(sqlite3.IntegrityError, match="inventory_id is immutable"):
            connection.execute(
                "UPDATE inventory_units SET inventory_id = ? WHERE inventory_id = ?",
                ("INV-999999", "INV-000002"),
            )
        connection.rollback()
        connection.execute("DELETE FROM inventory_units WHERE inventory_id = ?", ("INV-000002",))
        connection.commit()

    next_unit, _ = repository.create_unit(sample_input(), source_message_id="102")
    assert next_unit.inventory_id == "INV-000003"


def test_repository_uses_environment_path_and_parameterized_values(tmp_path, monkeypatch):
    database_path = tmp_path / "override" / "inventoryiq.db"
    monkeypatch.setenv("INVENTORY_DATABASE_PATH", str(database_path))

    repository = InventoryRepository()
    item, _ = repository.create_unit(
        sample_input(name="Robert'); DROP TABLE inventory_units;--"),
        source_message_id="quoted-message",
    )

    assert resolve_database_path() == database_path
    assert repository.get(item.inventory_id).product_name == "Robert'); DROP TABLE inventory_units;--"


def test_repository_migrates_legacy_cost_to_subtotal_and_after_tax_total(tmp_path):
    database_path = tmp_path / "legacy.db"
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            """
            CREATE TABLE inventory_units (
                inventory_id TEXT PRIMARY KEY,
                location TEXT NOT NULL,
                purchase_date TEXT NOT NULL,
                item_type TEXT NOT NULL,
                style_code TEXT NOT NULL,
                product_name TEXT NOT NULL,
                size TEXT NOT NULL,
                cost REAL NOT NULL,
                status TEXT NOT NULL,
                source_identifier TEXT NOT NULL DEFAULT '',
                stockx_product_id TEXT NOT NULL DEFAULT '',
                stockx_variant_id TEXT NOT NULL DEFAULT '',
                sheet_row INTEGER,
                sheet_sync_status TEXT NOT NULL,
                sheet_sync_error TEXT,
                source_message_id TEXT UNIQUE,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                sheet_synced_at TEXT
            )
            """
        )
        connection.execute(
            """
            INSERT INTO inventory_units VALUES (
                'INV-000001', 'S1', '03/15/2019', 'Footwear', 'ZZ0001-903',
                'BRAND TEST SHOE', '10', 100, 'Pending', '', '', '', 2,
                'synced', NULL, 'message-1', 'created', 'updated', 'synced-at'
            )
            """
        )
        connection.commit()

    repository = InventoryRepository(database_path)
    item = repository.get("INV-000001")

    assert item.price_paid == 100.0
    assert item.total_cost == 113.0
    assert item.cost == 100.0
    with sqlite3.connect(database_path) as connection:
        columns = [row[1] for row in connection.execute("PRAGMA table_info(inventory_units)")]
    assert "price_paid" in columns
    assert "total_cost" in columns
    assert "cost" not in columns


def test_database_schema_is_versioned_and_initialized_once_per_file(tmp_path, monkeypatch):
    database_path = tmp_path / "versioned.db"
    InventoryRepository(database_path)
    with sqlite3.connect(database_path) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
    assert version == database_schema.CURRENT_SCHEMA_VERSION

    migrate = pytest.fail
    monkeypatch.setattr(database_schema, "migrate_to_version_1", migrate)
    InventoryRepository(database_path)


def test_total_cost_uses_currency_rounding():
    assert calculate_total_cost(69.98) == 79.08


def test_creation_batches_operational_cells_and_id_without_overwriting_formulas(tmp_path):
    sheet = FakeInventorySheet([inventory_header(), inventory_row()])
    repository = InventoryRepository(tmp_path / "inventory.db")
    original_formula = sheet.rows[1][11]

    result = create_inventory_unit(
        sample_input(),
        "source-1",
        sheet=sheet,
        repository=repository,
    )

    assert result.item.inventory_id == "INV-000001"
    assert result.sheet_synced is True
    assert result.item.sheet_row == 3
    assert sheet.rows[0][16] == "Inventory ID"
    assert sheet.rows[2][16] == "INV-000001"
    assert sheet.rows[1][11] == original_formula
    # Column J is unrecognized, so it is skipped rather than overwritten.
    assert [update["range"] for update in sheet.batch_updates[0]] == ["A3:I3", "K3:K3", "Q3"]

    repeated = create_inventory_unit(
        sample_input(),
        "source-1",
        sheet=sheet,
        repository=repository,
    )
    assert repeated.created is False
    assert repeated.item.inventory_id == "INV-000001"
    assert len(sheet.batch_updates) == 1


def test_sheet_failure_preserves_unit_and_retry_never_allocates_another_id(tmp_path):
    sheet = FakeInventorySheet([inventory_header()])
    sheet.fail_batch_before_apply = True
    repository = InventoryRepository(tmp_path / "inventory.db")

    created = create_inventory_unit(
        sample_input(),
        "source-failure",
        sheet=sheet,
        repository=repository,
    )

    assert created.item.inventory_id == "INV-000001"
    assert created.sheet_synced is False
    assert created.item.sheet_sync_status == SYNC_FAILED

    sheet.fail_batch_before_apply = False
    retried = retry_inventory_sheet_sync(
        "INV-000001", sheet=sheet, repository=repository
    )
    assert retried[0].sheet_synced is True
    assert repository.get("INV-000001").sheet_sync_status == SYNCED
    assert sheet.rows[1][16] == "INV-000001"

    no_op = retry_inventory_sheet_sync("INV-000001", sheet=sheet, repository=repository)
    assert no_op[0].already_synced is True
    assert len(sheet.batch_updates) == 1


def test_retry_recovers_ambiguous_sheet_success_by_finding_existing_id(tmp_path):
    sheet = FakeInventorySheet([inventory_header()])
    sheet.fail_batch_after_apply = True
    repository = InventoryRepository(tmp_path / "inventory.db")

    created = create_inventory_unit(
        sample_input(),
        "source-ambiguous",
        sheet=sheet,
        repository=repository,
    )
    assert created.sheet_synced is False
    assert sheet.rows[1][16] == "INV-000001"

    retried = retry_inventory_sheet_sync(
        "INV-000001", sheet=sheet, repository=repository
    )
    assert retried[0].sheet_row == 2
    assert len(sheet.rows) == 2
    assert len(sheet.batch_updates) == 1


def test_id_column_is_added_after_existing_table_without_shifting_it():
    tables = [
        {
            "tableId": "table-1",
            "range": {
                "startRowIndex": 0,
                "endRowIndex": 3,
                "startColumnIndex": 0,
                "endColumnIndex": 16,
            },
        }
    ]
    sheet = FakeInventorySheet([inventory_header()], tables=tables)

    column = ensure_inventory_id_column(sheet)

    assert column == 17
    assert sheet.updates == [("Q1", [["Inventory ID"]])]


def test_backfill_assigns_identical_rows_separately_and_reports_bad_existing_ids(tmp_path):
    rows = [
        inventory_header(with_id=True),
        inventory_row(),
        inventory_row(),
        inventory_row("INV-000050"),
        inventory_row("INV-000050"),
        inventory_row("legacy-7"),
    ]
    sheet = FakeInventorySheet(rows)
    repository = InventoryRepository(tmp_path / "inventory.db")

    result = backfill_inventory_ids(sheet=sheet, repository=repository)

    assert [entry["inventory_id"] for entry in result.assigned] == [
        "INV-000001",
        "INV-000002",
        "INV-000003",
    ]
    assert sheet.rows[1][16] != sheet.rows[2][16]
    # INV-000050 is on two rows and the database has no unit to tell them
    # apart, so neither row is changed or imported.
    assert result.imported_existing == []
    assert repository.get("INV-000050") is None
    assert {(entry["row"], entry["inventory_id"]) for entry in result.duplicate_ids} == {
        (4, "INV-000050"),
        (5, "INV-000050"),
    }
    assert {failure["row"] for failure in result.failures} == {4, 5}
    assert sheet.rows[3][16] == sheet.rows[4][16] == "INV-000050"
    assert result.malformed_ids == [
        {
            "row": 6,
            "inventory_id": "LEGACY-7",
            "replacement_inventory_id": "INV-000003",
        }
    ]
    assert sheet.rows[5][16] == "INV-000003"
    assert len(sheet.batch_updates) == 1
    assert len(sheet.batch_updates[0]) == 3


def test_a_failed_backfill_write_is_replaced_never_reused(tmp_path):
    sheet = FakeInventorySheet([inventory_header(with_id=True), inventory_row()])
    sheet.fail_batch_before_apply = True
    repository = InventoryRepository(tmp_path / "inventory.db")

    failed = backfill_inventory_ids(sheet=sheet, repository=repository)
    assert failed.failures[0]["inventory_id"] == "INV-000001"
    assert repository.get("INV-000001").sheet_sync_status == SYNC_FAILED

    sheet.fail_batch_before_apply = False
    second = backfill_inventory_ids(sheet=sheet, repository=repository)
    assert second.assigned == [{"row": 2, "inventory_id": "INV-000002"}]
    assert sheet.rows[1][16] == "INV-000002"
    assert second.unplaced_units == ["INV-000001"]


def test_retry_never_writes_a_failed_backfill_id_into_its_old_row(tmp_path):
    sheet = FakeInventorySheet([inventory_header(with_id=True), inventory_row()])
    sheet.fail_batch_before_apply = True
    repository = InventoryRepository(tmp_path / "inventory.db")
    backfill_inventory_ids(sheet=sheet, repository=repository)

    sheet.fail_batch_before_apply = False
    retried = retry_inventory_sheet_sync(sheet=sheet, repository=repository)

    assert retried[0].sheet_synced is False
    assert "inventory delete INV-000001 CONFIRM" in retried[0].error
    assert sheet.rows[1][16] == ""
    assert sheet.batch_updates == [] and sheet.updates == []


@pytest.mark.parametrize(
    ("price_paid", "expected_total"),
    [(69.98, "79.08"), ("0.10", "0.11"), (Decimal("164.50"), "185.89"), (70, "79.10")],
)
def test_unit_costs_are_exact_decimal_cents_end_to_end(tmp_path, price_paid, expected_total):
    repository = InventoryRepository(tmp_path / "inventory.db")
    values = InventoryUnitInput(
        location="S1",
        purchase_date="03/15/2019",
        item_type="Footwear",
        style_code="ZZ0001-903",
        product_name="BRAND TEST SHOE",
        size="10",
        price_paid=price_paid,
    )

    item, _ = repository.create_unit(values, source_message_id="exact-money")

    assert isinstance(item.price_paid, Decimal) and isinstance(item.total_cost, Decimal)
    assert item.total_cost == Decimal(expected_total)
    assert item.price_paid == Decimal(str(price_paid)).quantize(Decimal("0.01"))
    assert repository.get(item.inventory_id) == item


def shoe_row(inventory_id="", style="ZZ0001-903", size="10", price="80", total=" $90.40 "):
    row = inventory_row(inventory_id)
    row[6], row[8], row[10], row[11] = style, size, price, total
    return row


def alternate_shoe(inventory_id=""):
    return shoe_row(inventory_id, style="ZZ0007-901", size="7W", price="64", total="75")


def synced_sample_runner(repository, sheet_row):
    item, _ = repository.create_unit(
        InventoryUnitInput(
            location="S1", purchase_date="03/12/2019", item_type="Footwear",
            style_code="ZZ0016-920", product_name="SAMPLE RUNNER", size="9.5",
            price_paid=40.00, total_cost=45.20,
        ),
        sheet_row=sheet_row,
    )
    return repository.mark_sheet_synced(item.inventory_id, sheet_row)


def sample_runner(inventory_id):
    return shoe_row(inventory_id, style="ZZ0016-920", size="9.5", price="40.00", total="45.20")


def test_unchanged_backfill_uses_two_reads_and_preserves_timestamps(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    units = [synced_sample_runner(repository, sheet_row=n) for n in range(2, 14)]
    sheet = FakeInventorySheet([inventory_header(with_id=True), *(sample_runner(u.inventory_id) for u in units)])
    statements = []

    @event.listens_for(repository.engine, "before_cursor_execute")
    def collect(conn, cursor, statement, *args):
        if statement != "BEGIN IMMEDIATE":
            statements.append(statement)

    result = backfill_inventory_ids(sheet=sheet, repository=repository)

    assert len(result.valid_existing) == len(units) and not result.failures
    assert len(statements) <= 2 and all(sql.startswith("SELECT") for sql in statements)
    assert repository.list_units() == units
    assert not sheet.batch_updates


def test_backfill_repairs_failed_sync_even_when_row_is_unchanged(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    unit = synced_sample_runner(repository, sheet_row=2)
    repository.mark_sheet_sync_failed(unit.inventory_id, "503")
    sheet = FakeInventorySheet([inventory_header(with_id=True), sample_runner(unit.inventory_id)])
    backfill_inventory_ids(sheet=sheet, repository=repository)
    after = repository.get(unit.inventory_id)
    assert after.sheet_sync_status == SYNCED and after.sheet_sync_error is None


def test_a_row_inserted_above_a_unit_gets_a_new_id_not_the_units(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    unit = synced_sample_runner(repository, sheet_row=2)
    # A row moved in at row 2 pushes the unit's row down to 3.
    sheet = FakeInventorySheet([inventory_header(with_id=True), alternate_shoe(), sample_runner(unit.inventory_id)])

    result = backfill_inventory_ids(sheet=sheet, repository=repository)

    assert sheet.rows[1][16] == "INV-000002"
    assert sheet.rows[2][16] == unit.inventory_id
    assert result.duplicates_after_write == [] and result.unplaced_units == []
    assert repository.get(unit.inventory_id).total_cost == Decimal("45.20")


def test_a_duplicate_on_a_different_shoe_is_moved_off_and_the_owner_keeps_its_id(tmp_path):
    # The state the old backfill left: the moved-in row was given the unit's ID.
    repository = InventoryRepository(tmp_path / "inventory.db")
    unit = synced_sample_runner(repository, sheet_row=2)
    repository.update_costs_from_sheet(unit.inventory_id, 64, 75, 2)
    sheet = FakeInventorySheet(
        [inventory_header(with_id=True), alternate_shoe(unit.inventory_id), sample_runner(unit.inventory_id)]
    )

    result = backfill_inventory_ids(sheet=sheet, repository=repository)

    assert sheet.rows[1][16] == "INV-000002"
    assert sheet.rows[2][16] == unit.inventory_id
    assert result.duplicate_ids[0]["row"] == 2 and result.duplicate_ids[0]["first_row"] == 3
    # Backfill never changes a known unit's costs; reconcile does that, audited.
    kept = repository.get(unit.inventory_id)
    assert (kept.price_paid, kept.total_cost, kept.sheet_row) == (Decimal("64.00"), Decimal("75.00"), 3)
    assert repository.get("INV-000002").style_code == "ZZ0007-901"


def test_an_unknown_id_on_two_different_shoes_changes_nothing(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    sheet = FakeInventorySheet(
        [inventory_header(with_id=True), alternate_shoe("INV-000070"), sample_runner("INV-000070")]
    )

    result = backfill_inventory_ids(sheet=sheet, repository=repository)

    assert {failure["row"] for failure in result.failures} == {2, 3}
    assert sheet.batch_updates == []
    assert repository.get("INV-000070") is None


def test_moving_rows_around_never_changes_which_unit_an_id_belongs_to(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    first = synced_sample_runner(repository, sheet_row=2)
    sheet = FakeInventorySheet(
        [inventory_header(with_id=True), sample_runner(first.inventory_id), alternate_shoe(), shoe_row()]
    )
    backfill_inventory_ids(sheet=sheet, repository=repository)
    before = {row[16]: (row[6], row[8]) for row in sheet.rows[1:]}

    # Reverse the data rows and insert a new blank row at the top.
    sheet.rows = [sheet.rows[0], shoe_row(style="ZZ0030-924", size="9")] + sheet.rows[:0:-1]
    backfill_inventory_ids(sheet=sheet, repository=repository)

    after = {row[16]: (row[6], row[8]) for row in sheet.rows[1:]}
    assert {key: after[key] for key in before} == before
    assert len(after) == 4
    for inventory_id, (style, size) in after.items():
        unit = repository.get(inventory_id)
        assert (unit.style_code, unit.size) == (style, size)


def test_backfill_never_changes_a_known_units_costs(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    unit = synced_sample_runner(repository, sheet_row=2)
    # A bulk paste typo in the Sheet: $45.20 became $11.30.
    edited = shoe_row(unit.inventory_id, style="ZZ0016-920", size="9.5", price="10", total="11.30")
    sheet = FakeInventorySheet([inventory_header(with_id=True), edited])

    result = backfill_inventory_ids(sheet=sheet, repository=repository)

    assert result.valid_existing == [{"row": 2, "inventory_id": unit.inventory_id}]
    assert repository.get(unit.inventory_id).total_cost == Decimal("45.20")


class SortingSheet(FakeInventorySheet):
    """Swaps two rows after the first full read, like a sort during backfill."""

    def __init__(self, rows, swap):
        super().__init__(rows)
        self.swap, self.reads = swap, 0

    def get_all_values(self):
        self.reads += 1
        if self.reads == 2:
            first, second = self.swap
            self.rows[first], self.rows[second] = self.rows[second], self.rows[first]
        return super().get_all_values()


def test_a_row_that_moved_before_its_id_was_written_is_not_written(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    unit = synced_sample_runner(repository, sheet_row=3)
    # Row 2 (alternate shoe) and row 3 (the unit) swap places before the write.
    sheet = SortingSheet([inventory_header(with_id=True), alternate_shoe(), sample_runner(unit.inventory_id)], swap=(1, 2))

    result = backfill_inventory_ids(sheet=sheet, repository=repository)

    new_id = result.changed_rows[0]["inventory_id"]
    assert result.changed_rows == [{"row": 2, "inventory_id": new_id}]
    assert result.assigned == []
    # The unit's own row was never overwritten; the new unit is reported for inventory delete.
    assert sheet.rows[1][16] == unit.inventory_id and sheet.rows[2][16] == ""
    assert new_id in result.unplaced_units


class ShiftingWriteSheet(FakeInventorySheet):
    """Inserts a row at the top right before a batch write lands."""

    def batch_update(self, updates):
        self.rows.insert(1, alternate_shoe())
        return super().batch_update(updates)


def test_a_new_id_that_lands_on_another_shoe_is_reported(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    sheet = ShiftingWriteSheet([inventory_header(with_id=True), sample_runner("")])

    result = backfill_inventory_ids(sheet=sheet, repository=repository)

    assert [entry["inventory_id"] for entry in result.misplaced_after_write] == ["INV-000001"]
    # Remembered on the unit until the ID is back on its own shoe's row.
    assert repository.get("INV-000001").identity_hold == (
        "INV-000001 is on row 2 (ZZ0007-901 7W); move it to the ZZ0016-920 size 9.5 row"
    )


def test_a_database_newer_than_the_code_is_refused(tmp_path):
    path = tmp_path / "future.db"
    connection = sqlite3.connect(path)
    connection.execute(f"PRAGMA user_version = {database_schema.CURRENT_SCHEMA_VERSION + 1}")
    connection.close()

    with pytest.raises(RuntimeError, match="is newer than supported version"):
        database_schema.ensure_database_schema(path)


def test_backfill_stores_purchase_dates_as_mm_dd_yyyy_so_reconcile_sees_no_change(tmp_path):
    from services.inventory_reconcile import reconcile_sheet_to_db

    repository = InventoryRepository(tmp_path / "inventory.db")
    new_row, imported_row, unsure_row = inventory_row(), inventory_row("INV-000040"), inventory_row()
    new_row[1], imported_row[1], unsure_row[1] = "7/2/2026", "7/2/26", "unsure"
    unsure_row[6] = "ZZ0007-901"
    sheet = FakeInventorySheet([inventory_header(with_id=True), new_row, imported_row, unsure_row])

    backfill_inventory_ids(sheet=sheet, repository=repository)

    assert {unit.style_code: unit.purchase_date for unit in repository.list_units()} == {
        "ZZ0001-903": "07/02/2026", "ZZ0007-901": "unsure",
    }
    assert repository.get("INV-000040").purchase_date == "07/02/2026"
    preview = reconcile_sheet_to_db(sheet=sheet, repository=repository)
    assert [c for c in preview.changes if c.field == "purchase_date"] == []
