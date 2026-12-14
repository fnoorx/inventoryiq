from decimal import Decimal

import pytest
from sqlalchemy import update

from scripts.database_transfer import transfer_database
from services.database import create_engine_for_url
from services.database_schema import ensure_database_schema
from services.database_tables import inventory_units
from services.inventory_reconcile import compute_reconcile, reconcile_sheet_to_db
from services.inventory_repository import InventoryRepository, InventoryUnitInput


# Standard headers plus an unrecognized column, then Inventory ID and Floor Override.
HEADERS = [
    "Location", "Purchase Date", "Sale Date", "Status", "Platform", "Item Type", "Style Code",
    "Product Name", "Size", " Extra Column ", " Price Paid ", " Total Cost ", " Payout ",
    " Profit ", " Margin ", " Notes ",
    "Inventory ID", "Floor Override",
]


class ReadOnlySheet:
    """Reconcile must never write to the Sheet; any write fails the test."""

    def __init__(self, rows):
        self.rows = [list(row) for row in rows]

    def get_all_values(self):
        return [list(row) for row in self.rows]

    def update(self, *args, **kwargs):
        raise AssertionError("reconcile wrote to the Sheet")

    batch_update = update


def sheet_row(
    inventory_id,
    *,
    status="Inventory",
    style_code="ZZ0001-903",
    product_name="BRAND TEST SHOE",
    size="10",
    price_paid=" $100.00 ",
    total_cost=" $113.00 ",
    floor_override="",
):
    return [
        "S1", "07/21/2026", "", status, "", "Footwear", style_code, product_name, size,
        "", price_paid, total_cost, "", "", "", "", inventory_id, floor_override,
    ]


def add_unit(repository, inventory_id, sheet_row_number=2, price_paid=100, total_cost=113):
    repository.import_unit(
        inventory_id,
        InventoryUnitInput(
            location="S1",
            purchase_date="07/21/2026",
            item_type="Footwear",
            style_code="ZZ0001-903",
            product_name="BRAND TEST SHOE",
            size="10",
            status="Inventory",
            price_paid=price_paid,
            total_cost=total_cost,
        ),
        sheet_row_number,
    )


@pytest.fixture
def repository(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    add_unit(repository, "INV-000001")
    return repository


def run(repository, rows, apply=False):
    return reconcile_sheet_to_db(apply=apply, sheet=ReadOnlySheet(rows), repository=repository)


def test_dry_run_reports_the_diff_and_writes_nothing(repository):
    before = repository.get("INV-000001")
    rows = [
        HEADERS,
        sheet_row("INV-000001", status="Sold", total_cost="$120.00", floor_override="$150"),
    ]

    result = run(repository, rows)

    assert not result.applied
    assert {(change.field, change.new_value) for change in result.changes} == {
        ("status", "Sold"),
        ("total_cost", 120.0),
        ("floor_override", Decimal("150.00")),
    }
    assert repository.get("INV-000001") == before
    assert repository.list_audit() == []


def test_apply_writes_changes_with_one_audit_row_per_field(repository):
    rows = [
        HEADERS,
        sheet_row(
            "inv-000001",
            status="Sold",
            product_name="BRAND RENAMED",
            size="10.5",
            price_paid="$106.19",
            total_cost="$120.00",
            floor_override="$150",
        ),
    ]

    result = run(repository, rows, apply=True)

    item = repository.get("INV-000001")
    assert result.applied and result.applied_ids == ["INV-000001"]
    assert (item.status, item.product_name, item.size) == ("Sold", "BRAND RENAMED", "10.5")
    assert (item.price_paid, item.total_cost) == (Decimal("106.19"), Decimal("120.00"))
    assert item.floor_override == Decimal("150.00")
    audit = {row["field"]: row for row in repository.list_audit("INV-000001")}
    assert set(audit) == {
        "status", "product_name", "size", "price_paid", "total_cost", "floor_override",
    }
    assert (audit["total_cost"]["old_value"], audit["total_cost"]["new_value"]) == (
        "113.00",
        "120.00",
    )
    assert (audit["floor_override"]["old_value"], audit["floor_override"]["new_value"]) == (
        None,
        "150.00",
    )
    assert {row["source"] for row in audit.values()} == {"sheet"}
    assert len({row["changed_at"] for row in audit.values()}) == 1

    # Repeating the check must not report changes due to float storage.
    again = run(repository, rows, apply=True)
    assert again.changes == [] and again.applied_ids == []
    assert len(repository.list_audit()) == 6


def test_name_casing_alone_does_not_change_the_inventory_record(repository):
    rows = [HEADERS, sheet_row("INV-000001", product_name="Brand Test Shoe")]

    assert run(repository, rows, apply=True).changes == []
    assert repository.get("INV-000001").product_name == "BRAND TEST SHOE"
    assert repository.list_audit() == []


@pytest.mark.parametrize(
    ("total_cost", "reason"),
    [
        ("", "Total Cost is blank"),
        (" $ -   ", "Total Cost is blank"),
        ("$0.00", "Total Cost must be greater than $0"),
        ("n/a", "Total Cost 'n/a' is not a number"),
    ],
)
def test_missing_or_bad_cost_blocks_the_unit_and_keeps_the_database_cost(
    repository, total_cost, reason
):
    rows = [HEADERS, sheet_row("INV-000001", total_cost=total_cost)]

    result = run(repository, rows, apply=True)

    item = repository.get("INV-000001")
    assert item.total_cost == 113.0
    assert item.repricer_blocked is True
    assert item.repricer_block_reason == reason
    assert result.blocked == [
        {"row": 2, "inventory_id": "INV-000001", "reason": reason, "new": True}
    ]
    assert {row["field"] for row in repository.list_audit()} == {
        "repricer_blocked",
        "repricer_block_reason",
    }


def test_fixing_the_cost_unblocks_the_unit(repository):
    run(repository, [HEADERS, sheet_row("INV-000001", price_paid="")], apply=True)
    assert repository.get("INV-000001").repricer_blocked

    result = run(repository, [HEADERS, sheet_row("INV-000001")], apply=True)

    item = repository.get("INV-000001")
    assert (item.repricer_blocked, item.repricer_block_reason) == (False, None)
    assert result.unblocked == [{"row": 2, "inventory_id": "INV-000001"}]


def test_rows_are_matched_only_by_a_valid_unique_inventory_id(repository):
    add_unit(repository, "INV-000002", sheet_row_number=3)
    rows = [
        HEADERS,
        sheet_row("", total_cost="$999.00"),
        sheet_row("INV-12", total_cost="$999.00"),
        sheet_row("INV-000002", total_cost="$130.00"),
        sheet_row("INV-000002", total_cost="$140.00"),
        sheet_row("INV-000099"),
        ["", "", "", "Sold"],  # no Location: not an inventory row
    ]

    result = run(repository, rows, apply=True)

    assert result.missing_ids == [2]
    assert result.malformed_ids == [{"row": 3, "inventory_id": "INV-12"}]
    assert result.duplicate_ids == [{"inventory_id": "INV-000002", "rows": [4, 5]}]
    assert result.unknown_ids == [{"row": 6, "inventory_id": "INV-000099"}]
    assert result.missing_from_sheet == ["INV-000001"]
    assert result.changes == []
    assert repository.get("INV-000002").total_cost == 113.0
    assert repository.list_audit() == []


def test_blank_text_cells_never_erase_database_values(repository):
    rows = [HEADERS, sheet_row("INV-000001", size="", style_code="zz0001-903")]

    result = run(repository, rows, apply=True)

    assert result.changes == []
    assert result.blank_text_cells == [
        {"row": 2, "inventory_id": "INV-000001", "field": "size"}
    ]
    assert repository.get("INV-000001").size == "10"


def test_floor_override_can_be_cleared_and_a_bad_one_blocks(repository):
    run(repository, [HEADERS, sheet_row("INV-000001", floor_override="150")], apply=True)

    run(repository, [HEADERS, sheet_row("INV-000001", floor_override="")], apply=True)
    assert repository.get("INV-000001").floor_override is None

    result = run(repository, [HEADERS, sheet_row("INV-000001", floor_override="-5")], apply=True)
    item = repository.get("INV-000001")
    assert item.floor_override is None
    assert item.repricer_block_reason == "Floor Override must be greater than $0"
    assert result.blocked[0]["new"]


def test_missing_floor_override_column_is_reported_not_guessed(repository):
    rows = [HEADERS[:-1], sheet_row("INV-000001")[:-1]]

    result = run(repository, rows)

    assert result.floor_override_column_missing
    assert result.changes == []


def test_missing_required_header_stops_before_reading_rows(repository):
    headers = [header for header in HEADERS if header.strip() != "Total Cost"]

    with pytest.raises(ValueError, match="missing required column\\(s\\): Total Cost"):
        run(repository, [headers, sheet_row("INV-000001")], apply=True)

    assert repository.list_audit() == []


def test_unit_changed_after_the_diff_is_not_overwritten(repository):
    units = {unit.inventory_id: unit for unit in repository.list_units()}
    _, changes_by_id = compute_reconcile(
        [HEADERS, sheet_row("INV-000001", status="Personal")],
        units,
    )
    repository.update_status_and_sheet_row("INV-000001", "Sold", 2)

    applied, conflicts = repository.apply_field_changes(changes_by_id, source="sheet")

    assert (applied, conflicts) == ([], ["INV-000001"])
    assert repository.get("INV-000001").status == "Sold"
    assert repository.list_audit() == []


def test_units_without_a_cost_are_reported_for_fixing(repository):
    # Simulates units the old backfill saved with $0, which new code refuses to create.
    add_unit(repository, "INV-800051", sheet_row_number=3)
    with repository.engine.begin() as connection:
        connection.execute(
            update(inventory_units)
            .where(inventory_units.c.inventory_id == "INV-800051")
            .values(price_paid=0, total_cost=0)
        )
    rows = [
        HEADERS,
        sheet_row("INV-000001"),
        sheet_row("INV-800051", style_code="ZZ0031-912", size="11", price_paid="", total_cost=""),
    ]

    result = run(repository, rows)

    assert result.missing_cost_units == [
        {
            "inventory_id": "INV-800051",
            "row": 3,
            "status": "Inventory",
            "style_code": "ZZ0001-903",
            "size": "10",
            "total_cost": 0.0,
        }
    ]


def test_reconciled_fields_and_audit_survive_a_database_transfer(repository, tmp_path):
    run(
        repository,
        [HEADERS, sheet_row("INV-000001", total_cost="$120.00", floor_override="150.5")],
        apply=True,
    )
    destination_path = tmp_path / "restored.db"
    ensure_database_schema(destination_path)
    destination = create_engine_for_url(f"sqlite:///{destination_path.as_posix()}")
    try:
        with repository.engine.connect() as source:
            transfer_database(source, destination, dry_run=False, processed_orders=set())
    finally:
        destination.dispose()

    restored = InventoryRepository(destination_path)
    assert restored.get("INV-000001") == repository.get("INV-000001")
    assert restored.get("INV-000001").floor_override == Decimal("150.50")
    assert restored.list_audit() == repository.list_audit()


def with_cells(row, **cells):
    """Set Sheet cells by header name (spaces and case ignored)."""

    names = [" ".join(header.split()).lower() for header in HEADERS]
    for name, value in cells.items():
        row[names.index(name.replace("_", " "))] = value
    return row


def test_purchase_date_location_and_item_type_reach_the_database(repository):
    rows = [HEADERS, with_cells(sheet_row("INV-000001"), purchase_date="7/2/2026", location="S2", item_type="Apparel")]

    run(repository, rows, apply=True)

    unit = repository.get("INV-000001")
    assert (unit.purchase_date, unit.location, unit.item_type) == ("07/02/2026", "S2", "Apparel")


def test_an_unreadable_purchase_date_is_reported_and_kept(repository):
    result = run(repository, [HEADERS, with_cells(sheet_row("INV-000001"), purchase_date="unsure")], apply=True)

    assert result.unreadable_cells == [
        {"row": 2, "inventory_id": "INV-000001", "field": "purchase_date", "value": "unsure"}
    ]
    assert repository.get("INV-000001").purchase_date == "07/21/2026"


def test_sale_details_reach_the_database(repository):
    rows = [
        HEADERS,
        with_cells(sheet_row("INV-000001", status="Sold"), sale_date="9/3/2026", platform="Market B", payout="$ 1,150.50"),
    ]

    run(repository, rows, apply=True)

    unit = repository.get("INV-000001")
    assert (unit.status, unit.sale_date, unit.platform, unit.payout) == (
        "Sold", "09/03/2026", "Market B", Decimal("1150.50"),
    )


def test_blank_sale_cells_erase_only_when_the_unit_is_no_longer_sold(repository):
    sold = [HEADERS, with_cells(sheet_row("INV-000001", status="Sold"), sale_date="9/3/2026", platform="StockX", payout="104.52")]
    run(repository, sold, apply=True)

    kept = run(repository, [HEADERS, sheet_row("INV-000001", status="Sold")], apply=True)
    assert repository.get("INV-000001").payout == Decimal("104.52")
    assert {entry["field"] for entry in kept.blank_text_cells} == {"sale_date", "platform", "payout"}

    # Undoing a mistaken sale: status back to Inventory and the sale cells cleared.
    run(repository, [HEADERS, sheet_row("INV-000001", status="Inventory")], apply=True)
    unit = repository.get("INV-000001")
    assert (unit.status, unit.sale_date, unit.platform, unit.payout) == ("Inventory", None, None, None)


def test_fields_the_bot_has_not_written_to_the_sheet_yet_are_not_read_back(repository):
    from services.inventory_repository import FieldChange

    repository.apply_field_changes(
        {"INV-000001": [FieldChange("status", "Inventory", "Sold")]},
        source="stockx_sync",
        mark_sheet_pending=True,
    )

    result = run(repository, [HEADERS, sheet_row("INV-000001", status="Inventory")], apply=True)

    assert repository.get("INV-000001").status == "Sold"
    assert result.pending_skipped == [{"inventory_id": "INV-000001", "fields": ["status"]}]
    assert all(change.field != "status" for change in result.changes)


def test_a_row_that_looks_like_a_different_shoe_changes_nothing(repository):
    # A misplaced ID: another shoe's row now holds INV-000001.
    rows = [HEADERS, sheet_row("INV-000001", style_code="ZZ0007-901", size="7W", total_cost="$110.00")]

    result = run(repository, rows, apply=True)

    # The only change: the unit goes on identity hold.
    assert [c.field for c in result.changes] == ["identity_hold"] and result.applied_ids == ["INV-000001"]
    assert result.different_shoe == [
        {"row": 2, "inventory_id": "INV-000001", "unit": "ZZ0001-903 10", "row_shoe": "ZZ0007-901 7W"}
    ]
    unit = repository.get("INV-000001")
    assert (unit.style_code, unit.size, unit.total_cost) == ("ZZ0001-903", "10", Decimal("113.00"))
    assert unit.identity_hold == "INV-000001 is on row 2 (ZZ0007-901 7W); move it to the ZZ0001-903 size 10 row"


def test_fixing_only_the_style_code_or_only_the_size_still_applies(repository):
    style_fix = run(repository, [HEADERS, sheet_row("INV-000001", style_code="ZZ0001-904")])
    size_fix = run(repository, [HEADERS, sheet_row("INV-000001", size="10.5")])

    assert [c.field for c in style_fix.changes] == ["style_code"] and style_fix.different_shoe == []
    assert [c.field for c in size_fix.changes] == ["size"] and size_fix.different_shoe == []


def hold(repository, reason="INV-000001 is on row 2 (BBB-002 10); move it to the ZZ0001-903 size 10 row"):
    from services.inventory_repository import FieldChange

    repository.apply_field_changes({"INV-000001": [FieldChange("identity_hold", None, reason)]}, source="test")
    return reason


def test_a_held_unit_is_not_read_from_a_row_that_shares_only_its_size(repository):
    # The reported case: the misplaced row is another style in the same size, so the
    # different-shoe guard alone would treat it as a style typo and copy it.
    reason = hold(repository)
    rows = [HEADERS, sheet_row("INV-000001", style_code="BBB-002", total_cost="$11.30")]

    for _ in range(2):
        result = run(repository, rows, apply=True)
        assert result.changes == [] and result.identity_held == [{"row": 2, "inventory_id": "INV-000001", "reason": reason}]

    unit = repository.get("INV-000001")
    assert (unit.style_code, unit.total_cost, unit.identity_hold) == ("ZZ0001-903", Decimal("113.00"), reason)


def test_the_hold_lifts_once_the_id_is_back_on_its_own_shoe_and_edits_apply(repository):
    reason = hold(repository)
    rows = [HEADERS, sheet_row("INV-000001", total_cost="$120.00")]

    result = run(repository, rows, apply=True)

    assert result.holds_cleared == ["INV-000001"]
    assert {(c.field, c.new_value) for c in result.changes} == {("identity_hold", None), ("total_cost", 120.0)}
    unit = repository.get("INV-000001")
    assert unit.identity_hold is None and unit.total_cost == Decimal("120.00")
    cleared = [a for a in repository.list_audit() if a["field"] == "identity_hold" and a["new_value"] is None]
    assert [a["old_value"] for a in cleared] == [reason]
