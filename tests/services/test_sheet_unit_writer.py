from decimal import Decimal

from services.inventory_repository import FieldChange, InventoryRepository
from services.sheet_unit_writer import flush_pending, repair_bot_columns, write_unit_fields
from tests.services.test_stockx_order_sheet_sync import COLUMN, FakeSheet, HEADERS, add_unit, sheet_from


class ShiftingSheet(FakeSheet):
    """Someone inserts a row above the data right as the bot writes."""

    def batch_update(self, updates, **options):
        super().batch_update(updates, **options)
        self.rows.insert(1, [""] * len(HEADERS))


def pend(repository, inventory_id, **values):
    unit = repository.get(inventory_id)
    applied, _ = repository.apply_field_changes(
        {inventory_id: [FieldChange(name, getattr(unit, name), value) for name, value in values.items()]},
        source="test",
        mark_sheet_pending=True,
    )
    assert applied == [inventory_id]


def test_values_go_to_the_row_holding_the_id_and_are_typed_like_a_person(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    add_unit(repository, 1, "Consigned")
    add_unit(repository, 2, "Consigned")
    sheet = sheet_from(repository, order=["INV-000002", "INV-000001"])

    result = write_unit_fields(
        sheet, {"INV-000001": {"sale_date": "07/01/2026", "payout": Decimal("120.50"), "status": "Sold"}}
    )

    assert result.written == {"INV-000001": {"sale_date": "07/01/2026", "payout": Decimal("120.50"), "status": "Sold"}}
    assert {u["range"]: u["values"][0][0] for u in sheet.batch_updates[0]} == {
        "C3": "07/01/2026", "L3": "120.50", "D3": "Sold",
    }
    assert sheet.options == [{"value_input_option": "USER_ENTERED"}]


def test_missing_and_duplicate_rows_are_reported_not_guessed(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    add_unit(repository, 1, "Consigned")
    sheet = sheet_from(repository)
    sheet.rows.append(list(sheet.rows[1]))

    result = write_unit_fields(sheet, {"INV-000001": {"status": "Sold"}, "INV-000009": {"status": "Sold"}})

    assert result.duplicate_rows == ["INV-000001"] and result.not_in_sheet == ["INV-000009"]
    assert sheet.batch_updates == []


def test_flush_writes_pending_fields_and_clears_only_what_is_still_current(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    add_unit(repository, 1, "Pending")
    pend(repository, "INV-000001", status="Consigned", stockx_listing_id="L-1", product_name="Brand ModelA Low SE")
    sheet = sheet_from(repository)
    sheet.rows[1][COLUMN["Status"]] = "Pending"
    sheet.rows[1][COLUMN["StockX Listing ID"]] = ""

    result = flush_pending(sheet, repository)

    assert result.written == {"INV-000001": {"status": "Consigned", "stockx_listing_id": "L-1",
                                             "product_name": "Brand ModelA Low SE"}}
    assert sheet.cell("INV-000001", "Status") == "Consigned"
    assert sheet.cell("INV-000001", "Product Name") == "BRAND MODELA LOW SE"
    assert repository.get("INV-000001").product_name == "Brand ModelA Low SE"
    assert repository.get("INV-000001").sheet_pending_fields is None

    # A value the database changed again after it was written stays pending.
    pend(repository, "INV-000001", status="Inventory")
    repository.clear_sheet_pending("INV-000001", {"status": "Consigned"})
    assert repository.get("INV-000001").sheet_pending_fields == "status"


def test_rows_moved_during_a_write_stay_pending_and_the_hit_row_is_rewritten(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    add_unit(repository, 1, "Consigned")
    add_unit(repository, 2, "Consigned")
    pend(repository, "INV-000002", status="Sold", product_name="Brand ModelA Low SE")
    sheet = ShiftingSheet(sheet_from(repository).rows)

    result = flush_pending(sheet, repository)

    assert result.moved == ["INV-000002"] and result.written == {}
    # INV-000001's row was hit (it now sits where INV-000002 was): queued for a rewrite.
    assert result.overwritten == {"INV-000001": ["product_name", "status"]}
    assert repository.get("INV-000001").sheet_pending_fields == "product_name,status"
    assert repository.get("INV-000002").sheet_pending_fields == "product_name,status"


def test_a_failed_write_keeps_everything_pending(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    add_unit(repository, 1, "Consigned")
    pend(repository, "INV-000001", status="Sold")
    sheet = sheet_from(repository)
    sheet.fail_writes = 1

    result = flush_pending(sheet, repository)

    assert result.error == "Sheets API 503"
    assert repository.get("INV-000001").sheet_pending_fields == "status"


def test_repair_blanks_stale_listing_ids_but_never_a_typed_order_number(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    add_unit(repository, 1, "Consigned", listing_id="L-1")
    add_unit(repository, 2, "Consigned")
    sheet = sheet_from(repository)
    sheet.rows[1][COLUMN["StockX Listing ID"]] = ""
    sheet.rows[2][COLUMN["StockX Listing ID"]] = "L-OLD"
    sheet.rows[2][COLUMN["Order Number"]] = "04-TYPED"

    result = repair_bot_columns(sheet, repository)

    assert sheet.cell("INV-000001", "StockX Listing ID") == "L-1"
    assert sheet.cell("INV-000002", "StockX Listing ID") == ""
    assert sheet.cell("INV-000002", "Order Number") == "04-TYPED"
    assert len(sheet.batch_updates[0]) == 2 and result.error is None


def test_a_sale_that_conflicts_is_not_marked_processed(tmp_path):
    from services.processed_order_repository import ProcessedOrderRepository

    repository = InventoryRepository(tmp_path / "inventory.db")
    add_unit(repository, 1, "Consigned")

    applied, conflicts = repository.apply_field_changes(
        {"INV-000001": [FieldChange("status", "Inventory", "Sold")]},  # stale old value
        source="stockx_sync",
        mark_sheet_pending=True,
        processed_order="02-AAA",
    )

    assert (applied, conflicts) == ([], ["INV-000001"])
    assert ProcessedOrderRepository(repository.database_path).list_order_numbers() == set()
    assert repository.get("INV-000001").sheet_pending_fields is None


def test_a_unit_on_identity_hold_stays_pending_and_is_never_written(tmp_path):
    from services.inventory_repository import FieldChange, InventoryRepository
    from services.sheet_unit_writer import flush_pending, repair_bot_columns

    repository = InventoryRepository(tmp_path / "inventory.db")
    held = add_unit(repository, 1, "Consigned")
    repository.apply_field_changes(
        {held: [FieldChange("status", "Consigned", "Sold"), FieldChange("stockx_listing_id", None, "L-1")]},
        source="test", mark_sheet_pending=True,
    )
    repository.apply_field_changes({held: [FieldChange("identity_hold", None, "on another shoe's row")]}, source="test")
    sheet = sheet_from(repository)

    flush_pending(sheet, repository)
    repair_bot_columns(sheet, repository)

    assert sheet.batch_updates == []
    assert set(repository.get(held).pending_sheet_fields) == {"status", "stockx_listing_id"}
