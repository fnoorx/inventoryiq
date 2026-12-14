from decimal import Decimal

import pytest

from services.inventory_repository import InventoryRepository, InventoryUnitInput
from services.inventory_service import sync_inventory_unit_to_sheet
from tests.services.test_inventory_identity import FakeInventorySheet, inventory_header


def inputs():
    return InventoryUnitInput(location="S1", purchase_date="10/31/2026", item_type="Footwear",
                              style_code="TEST-GS", product_name="Test shoe (GS)", size="6Y",
                              price_paid=Decimal("100.00"), total_cost=Decimal("105.00"),
                              receipt_reference="0000123-REFERENCE")


def test_sheet_mirror_keeps_reference_and_five_percent_cost_with_same_inventory_id(tmp_path):
    repository = InventoryRepository(tmp_path / "reference.db")
    sheet = FakeInventorySheet([inventory_header(with_id=True) + ["Receipt Reference"]])
    unit, _ = repository.create_unit(inputs())
    before = sheet.get_all_values()
    result = sync_inventory_unit_to_sheet(unit, sheet=sheet, repository=repository)
    assert result.sheet_synced
    columns = {value.strip(): index for index, value in enumerate(sheet.rows[0])}
    row = sheet.rows[1]
    assert row[columns["Receipt Reference"]] == "0000123-REFERENCE"
    assert row[columns["Total Cost"]] == 105.0
    assert row[columns["Inventory ID"]] == unit.inventory_id
    assert sheet.rows[0] == before[0]
    snapshot = sheet.get_all_values()
    retry = sync_inventory_unit_to_sheet(repository.get(unit.inventory_id), sheet=sheet, repository=repository)
    assert retry.sheet_synced and sheet.get_all_values() == snapshot
    repository.engine.dispose()


def test_missing_receipt_header_stops_before_sheet_writes_and_keeps_db_reference(tmp_path):
    repository = InventoryRepository(tmp_path / "reference.db")
    sheet = FakeInventorySheet([inventory_header(with_id=True)])
    unit, _ = repository.create_unit(inputs())
    before = sheet.get_all_values()
    result = sync_inventory_unit_to_sheet(unit, sheet=sheet, repository=repository)
    assert not result.sheet_synced and "Receipt Reference" in result.error
    assert sheet.get_all_values() == before and sheet.updates == []
    assert repository.get(unit.inventory_id).receipt_reference == "0000123-REFERENCE"
    repository.engine.dispose()


def test_ambiguous_success_retry_checks_existing_reference_and_cost_by_id(tmp_path):
    repository = InventoryRepository(tmp_path / "reference.db")
    sheet = FakeInventorySheet([inventory_header(with_id=True) + ["Receipt Reference"]])
    unit, _ = repository.create_unit(inputs())
    sheet.fail_batch_after_apply = True
    first = sync_inventory_unit_to_sheet(unit, sheet=sheet, repository=repository)
    assert not first.sheet_synced and len(sheet.rows) == 2
    before = sheet.get_all_values()
    retried = sync_inventory_unit_to_sheet(unit, sheet=sheet, repository=repository)
    assert retried.sheet_synced and sheet.get_all_values() == before
    assert len(sheet.rows) == 2
    repository.engine.dispose()


@pytest.mark.parametrize("column,value", [("Receipt Reference", "OTHER"), ("Total Cost", "113.00")])
def test_existing_id_with_conflicting_reference_or_cost_is_not_overwritten(tmp_path, column, value):
    repository = InventoryRepository(tmp_path / "reference.db")
    sheet = FakeInventorySheet([inventory_header(with_id=True) + ["Receipt Reference"]])
    unit, _ = repository.create_unit(inputs())
    assert sync_inventory_unit_to_sheet(unit, sheet=sheet, repository=repository).sheet_synced
    index = [header.strip() for header in sheet.rows[0]].index(column)
    sheet.rows[1][index] = value
    before = sheet.get_all_values()
    result = sync_inventory_unit_to_sheet(unit, sheet=sheet, repository=repository)
    assert not result.sheet_synced
    assert sheet.get_all_values() == before
    repository.engine.dispose()
