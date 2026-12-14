"""Ordinary sync/reconcile paths cannot bypass reviewed Delete/Restore."""
import pytest
from sqlalchemy import update

from services.database_tables import inventory_units
from services.inventory_reconcile import compute_reconcile
from services.inventory_repository import FieldChange, InventoryRepository
from services.inventory_service import sync_inventory_unit_to_sheet
from services.repricer_run import write_min_asks
from services.sheet_unit_writer import flush_pending, repair_bot_columns
from tests.services.test_inventory_reconcile import HEADERS, add_unit, sheet_row


class UnusedSheet:
    def get_all_values(self):
        pytest.fail("A generic writer must not read or write a lifecycle-owned row")


@pytest.mark.parametrize("status,marker", [("Deleted", None), ("Deleted", "__delete__"), ("Inventory", "__restore__")])
def test_generic_writers_and_field_changes_leave_lifecycle_unit_unchanged(tmp_path, status, marker):
    repository = InventoryRepository(tmp_path / "guard.db")
    add_unit(repository, "INV-000001")
    try:
        with repository.engine.begin() as connection:
            connection.execute(update(inventory_units).values(status=status, sheet_pending_fields=marker))
        unit = repository.get("INV-000001")
        sheet = UnusedSheet()
        assert not sync_inventory_unit_to_sheet(unit, sheet=sheet, repository=repository).sheet_synced
        assert flush_pending(sheet, repository).written == {}
        assert repair_bot_columns(sheet, repository).written == {}
        assert write_min_asks(sheet, [], repository).written == {}
        applied, conflicts = repository.apply_field_changes(
            {unit.inventory_id: [FieldChange("location", unit.location, "Changed")]}, source="test_generic")
        assert applied == [] and conflicts == [unit.inventory_id]
        assert repository.get(unit.inventory_id) == unit
        assert repository.list_audit() == []
        with pytest.raises(ValueError, match="history is retained"):
            repository.delete_unit(unit.inventory_id)
        assert repository.get(unit.inventory_id) == unit
    finally:
        repository.engine.dispose()


def test_reconcile_cannot_revive_deleted_or_create_deleted_status(tmp_path):
    repository = InventoryRepository(tmp_path / "reconcile.db")
    add_unit(repository, "INV-000001")
    try:
        unit = repository.get("INV-000001")
        result, changes = compute_reconcile([HEADERS, sheet_row(unit.inventory_id, status="Deleted")], {unit.inventory_id: unit})
        assert changes == {} and result.pending_skipped
        with repository.engine.begin() as connection:
            connection.execute(update(inventory_units).values(status="Deleted"))
        unit = repository.get(unit.inventory_id)
        result, changes = compute_reconcile([HEADERS, sheet_row(unit.inventory_id)], {unit.inventory_id: unit})
        assert changes == {} and result.pending_skipped
        assert compute_reconcile([HEADERS], {unit.inventory_id: unit})[0].missing_from_sheet == []
    finally:
        repository.engine.dispose()
