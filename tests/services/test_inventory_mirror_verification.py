from decimal import Decimal
from dataclasses import replace

import pytest

from services.inventory_repository import InventoryRepository
from services.inventory_service import create_inventory_unit, sync_inventory_unit_to_sheet
from tests.services.test_inventory_identity import FakeInventorySheet, inventory_header, sample_input


class EvaluatingSheet(FakeInventorySheet):
    """Simulate the Sheet's evaluated 13% Total Cost formula."""
    def get_all_values(self):
        rows = super().get_all_values()
        headers = [str(x).strip().lower() for x in rows[0]]
        price, total = headers.index("price paid"), headers.index("total cost")
        for row in rows[1:]:
            if len(row) > total and row[price] and not row[total]:
                row[total] = str((Decimal(str(row[price])) * Decimal("1.13")).quantize(Decimal("0.01")))
        return rows


@pytest.fixture
def setup(tmp_path):
    repo = InventoryRepository(tmp_path / "test.sqlite3")
    sheet = EvaluatingSheet([inventory_header(with_id=True) + ["Receipt Reference"]])
    return repo, sheet


def test_lost_append_response_recovered_only_after_full_readback(setup):
    repo, sheet = setup
    name = "Brand Test Shoe"
    sheet.fail_batch_after_apply = True
    created = create_inventory_unit(sample_input(name), source_message_id="10", sheet=sheet, repository=repo)
    assert not created.sheet_synced
    name_column = sheet.rows[0].index("Product Name")
    assert sheet.rows[1][name_column] == "BRAND TEST SHOE"
    result = sync_inventory_unit_to_sheet(repo.get(created.item.inventory_id), sheet=sheet, repository=repo)
    assert result.sheet_synced and len(sheet.rows) == 2
    assert repo.get(created.item.inventory_id).product_name == name

    # A row written before uppercase mirroring is still the same product.
    sheet.rows[1][name_column] = name
    result = sync_inventory_unit_to_sheet(repo.get(created.item.inventory_id), sheet=sheet, repository=repo)
    assert result.sheet_synced and len(sheet.rows) == 2
    assert sheet.rows[1][name_column] == name


@pytest.mark.parametrize("field,value", [
    ("Style Code", "WRONG"), ("Product Name", "Wrong shoe"),
    (" Price Paid ", "181"), (" Total Cost ", ""),
    ("Receipt Reference", "other"),
])
def test_existing_id_with_conflict_stays_pending(setup, field, value):
    repo, sheet = setup
    sheet.fail_batch_after_apply = True
    created = create_inventory_unit(sample_input(), source_message_id="11", sheet=sheet, repository=repo)
    column = sheet.rows[0].index(field)
    sheet.rows[1][column] = value
    # A genuinely missing evaluated cost, not the formula used by this fake.
    if field == " Total Cost ":
        sheet.get_all_values = lambda: [list(row) for row in sheet.rows]
    before = [list(row) for row in sheet.rows]
    result = sync_inventory_unit_to_sheet(repo.get(created.item.inventory_id), sheet=sheet, repository=repo)
    assert not result.sheet_synced and sheet.rows == before


def test_stored_row_follows_moved_id_but_checks_contents(setup):
    repo, sheet = setup
    first = create_inventory_unit(sample_input(), source_message_id="12", sheet=sheet, repository=repo)
    assert first.sheet_synced
    sheet.rows.insert(1, [""] * len(sheet.rows[0]))
    unit = repo.get(first.item.inventory_id)
    result = sync_inventory_unit_to_sheet(unit, sheet=sheet, repository=repo)
    assert result.sheet_synced and result.sheet_row == 3
    sheet.rows[2][sheet.rows[0].index("Size")] = "11"
    assert not sync_inventory_unit_to_sheet(repo.get(unit.inventory_id), sheet=sheet, repository=repo).sheet_synced


def test_post_write_wrong_shoe_is_not_synced(setup):
    repo, sheet = setup
    original = sheet.batch_update
    def corrupt(updates):
        original(updates)
        sheet.rows[1][sheet.rows[0].index("Style Code")] = "WRONG"
    sheet.batch_update = corrupt
    result = create_inventory_unit(sample_input(), source_message_id="13", sheet=sheet, repository=repo)
    assert not result.sheet_synced


def test_sold_retry_uses_current_status_and_duplicate_id_is_rejected(setup):
    repo, sheet = setup
    created = create_inventory_unit(sample_input(), source_message_id="14", sheet=sheet, repository=repo)
    assert created.sheet_synced
    sheet.rows[1][sheet.rows[0].index("Status")] = "Sold"
    sold = replace(repo.get(created.item.inventory_id), status="Sold")
    assert sync_inventory_unit_to_sheet(sold, sheet=sheet, repository=repo).sheet_synced
    sheet.rows.append(list(sheet.rows[1]))
    assert not sync_inventory_unit_to_sheet(sold, sheet=sheet, repository=repo).sheet_synced


def test_exact_manual_cost_is_written_and_verified(setup):
    repo, sheet = setup
    values = replace(sample_input(), total_cost=Decimal("189.00"))
    created = create_inventory_unit(values, source_message_id="15", sheet=sheet, repository=repo)
    assert created.sheet_synced
    assert Decimal(str(sheet.rows[1][sheet.rows[0].index(" Total Cost ")])) == Decimal("189.00")
