import pytest
from sqlalchemy import insert, select

from services.database_tables import inventory_id_sequence, label_scans
from services.inventory_repository import FieldChange, InventoryRepository, InventoryUnitInput
from services.inventory_service import check_inventory_removal, remove_inventory_unit


HEADERS = ["Location", "Status", "Style Code", "Inventory ID"]


class ReadOnlySheet:
    def __init__(self, rows):
        self.rows = rows

    def get_all_values(self):
        return [list(row) for row in self.rows]


def unit_input(status="Pending"):
    return InventoryUnitInput(
        location="S2",
        purchase_date="09/22/2018",
        item_type="Footwear",
        style_code="ZZ0006-904",
        product_name="TEST TRAINER",
        size="8",
        status=status,
        price_paid=50.00,
    )


@pytest.fixture
def repository(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    repository.create_unit(unit_input(), source_message_id="add-1")
    repository.create_unit(unit_input(), source_message_id="add-2")
    return repository


def sheet_without(inventory_id):
    rows = [HEADERS, ["S2", "Pending", "ZZ0006-904", "INV-000001"]]
    return ReadOnlySheet([row for row in rows if row[-1] != inventory_id])


def test_removal_is_refused_while_the_unit_is_still_in_the_sheet(repository):
    sheet = ReadOnlySheet([HEADERS, ["S2", "Pending", "ZZ0006-904", "inv-000002"]])

    with pytest.raises(ValueError, match=r"still in the Sheet \(row 2\)"):
        remove_inventory_unit("INV-000002", sheet=sheet, repository=repository)

    assert repository.get("INV-000002") is not None


def test_removal_deletes_the_unit_and_its_history_but_never_reuses_its_id(repository):
    repository.apply_field_changes(
        {"INV-000002": [FieldChange("size", "8", "8.5")]},
        source="sheet",
    )

    removed = remove_inventory_unit("inv-000002", sheet=sheet_without("INV-000002"), repository=repository)

    assert removed.inventory_id == "INV-000002"
    assert repository.get("INV-000002") is None
    assert repository.list_audit("INV-000002") == []
    with repository.engine.connect() as connection:
        allocations = set(connection.execute(select(inventory_id_sequence.c.sequence_number)).scalars())
    assert 2 in allocations

    following, _ = repository.create_unit(unit_input(), source_message_id="add-3")
    assert following.inventory_id == "INV-000003"
    with pytest.raises(ValueError, match="already allocated: INV-000002"):
        repository.import_unit("INV-000002", unit_input(), sheet_row=5)


def test_sold_units_cannot_be_removed(repository):
    repository.update_status_and_sheet_row("INV-000002", "Sold", 3)

    with pytest.raises(ValueError, match="is Sold and cannot be removed"):
        check_inventory_removal("INV-000002", sheet=sheet_without("INV-000002"), repository=repository)
    with pytest.raises(ValueError, match="is Sold"):
        repository.delete_unit("INV-000002")


@pytest.mark.parametrize(
    ("inventory_id", "message"),
    [("INV-000099", "was not found"), ("INV-12", "not a valid inventory ID"), ("", "not a valid")],
)
def test_unknown_or_malformed_ids_are_refused(repository, inventory_id, message):
    with pytest.raises(ValueError, match=message):
        check_inventory_removal(inventory_id, sheet=sheet_without(None), repository=repository)


def test_a_linked_label_scan_is_unlinked_and_cancelled(repository):
    with repository.engine.begin() as connection:
        connection.execute(
            insert(label_scans).values(
                scan_id="SCAN-1",
                source_message_id="scan-message",
                source_attachment_id="attachment",
                image_sha256="a" * 64,
                state="confirmed",
                location="S2",
                purchase_date="09/22/2018",
                linked_inventory_id="INV-000002",
                created_at="now",
                updated_at="now",
            )
        )

    remove_inventory_unit("INV-000002", sheet=sheet_without("INV-000002"), repository=repository)

    with repository.engine.connect() as connection:
        scan = connection.execute(select(label_scans)).mappings().one()
    assert (scan["linked_inventory_id"], scan["state"]) == (None, "cancelled")
