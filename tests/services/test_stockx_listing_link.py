from decimal import Decimal

import pytest

from services.inventory_repository import FieldChange, InventoryRepository, InventoryUnitInput
from services.stockx_listing_link import (
    compute_listing_links,
    link_listing_manually,
    link_stockx_listings,
)
from services.stockx_selling import StockxReadError, parse_listing
from tests.services.test_stockx_history_link import FakeSheet


HEADERS = [
    "Location", "Purchase Date", "Sale Date", "Status", "Platform", "Item Type", "Style Code",
    "Product Name", "Size", "Price Paid", "Total Cost", "Payout", "Profit", "Margin", "Notes",
    "Inventory ID", "Floor Override", "Order Number", "StockX Listing ID",
]
LISTING_COLUMN = HEADERS.index("StockX Listing ID")


def listing(listing_id, *, inventory_type="FLEX", style="ZZ0014-902", size="7", status="ACTIVE",
            amount="150"):
    return {
        "listingId": listing_id,
        "status": status,
        "amount": amount,
        "currencyCode": "CAD",
        "inventoryType": inventory_type,
        "product": {"productId": "p-1", "styleId": style, "productName": "Brand Shoe"},
        "variant": {"variantId": f"v-{size}", "variantValue": size},
    }


class FakeReader:
    def __init__(self, active=(), single=None):
        self.active = list(active)
        self.single = single or {}
        self.requests_made = 0

    def active_listings(self):
        self.requests_made += 1
        return [parse_listing(item) for item in self.active]

    def listing(self, listing_id):
        self.requests_made += 1
        value = self.single.get(listing_id)
        if value is None or isinstance(value, Exception):
            raise value or StockxReadError(f"GET /selling/listings/{listing_id} returned 404")
        return value


@pytest.fixture
def repository(tmp_path):
    return InventoryRepository(tmp_path / "inventory.db")


def add(repository, status, *, price="20.00", style="ZZ0014-902", size="7", bought="09/22/2026"):
    item, _ = repository.create_unit(
        InventoryUnitInput(
            location="S2", purchase_date=bought, item_type="Footwear",
            style_code=style, product_name="Brand Shoe", size=size,
            status=status, price_paid=float(price),
        ),
        source_message_id=f"add-{status}-{price}-{style}-{size}-{len(repository.list_units())}",
    )
    return item.inventory_id


def set_field(repository, inventory_id, field, value):
    current = getattr(units(repository)[inventory_id], field)
    applied, _ = repository.apply_field_changes(
        {inventory_id: [FieldChange(field, current, value)]}, source="test"
    )
    assert applied == [inventory_id]


def units(repository):
    return {u.inventory_id: u for u in repository.list_units()}


def sheet_rows(repository, listing_ids=None):
    listing_ids = listing_ids or {}
    rows = [HEADERS]
    for u in repository.list_units():
        row = [""] * len(HEADERS)
        row[HEADERS.index("Status")] = u.status
        row[HEADERS.index("Inventory ID")] = u.inventory_id
        row[LISTING_COLUMN] = listing_ids.get(u.inventory_id, "")
        rows.append(row)
    return rows


def compute(repository, active, *, sheet_ids=None, old_statuses=None):
    all_units = units(repository)
    listings = [parse_listing(item) for item in active]
    return compute_listing_links(
        listings,
        all_units,
        set(all_units) if sheet_ids is None else sheet_ids,
        old_statuses or {},
    )


def linked(result):
    return {e["listing_id"]: (e["inventory_id"], e["new_status"]) for e in result.linked}


def test_flex_prefers_consigned_and_standard_prefers_inventory(repository):
    inventory = add(repository, "Inventory")
    consigned = add(repository, "Consigned")

    result, changes = compute(
        repository, [listing("L-flex"), listing("L-std", inventory_type="STANDARD")]
    )

    assert linked(result) == {"L-flex": (consigned, None), "L-std": (inventory, None)}
    assert changes[consigned] == [FieldChange("stockx_listing_id", None, "L-flex")]


@pytest.mark.parametrize(
    "status, inventory_type, new_status",
    [
        ("Inventory", "FLEX", "Consigned"),
        ("Pending", "FLEX", "Consigned"),
        ("Pending", "STANDARD", "Inventory"),
        ("Consigned", "STANDARD", "Inventory"),
    ],
)
def test_linking_sets_the_status_the_listing_type_implies(repository, status, inventory_type, new_status):
    inventory_id = add(repository, status)

    result, changes = compute(repository, [listing("L-1", inventory_type=inventory_type)])

    assert linked(result) == {"L-1": (inventory_id, new_status)}
    assert FieldChange("status", status, new_status) in changes[inventory_id]


def test_flex_takes_pending_before_inventory(repository):
    add(repository, "Inventory", bought="01/01/2026")
    pending = add(repository, "Pending", bought="09/01/2026")

    result, _ = compute(repository, [listing("L-1")])

    assert linked(result) == {"L-1": (pending, "Consigned")}


def test_every_unit_listed_links_each_to_its_own_floor_highest_ask_first(repository):
    # ZZ0014-902 size 7: three Consigned units at two costs, three listings.
    dear = add(repository, "Consigned", price="23.40")
    cheap_1 = add(repository, "Consigned", price="19.80")
    cheap_2 = add(repository, "Consigned", price="19.80")

    result, _ = compute(
        repository,
        [listing("L-1", amount="120"), listing("L-2", amount="140"), listing("L-3", amount="120")],
    )

    assert linked(result) == {
        "L-2": (dear, None),
        "L-1": (cheap_1, None),
        "L-3": (cheap_2, None),
    }
    assert result.held == []


def test_with_a_unit_left_over_the_earliest_purchases_are_listed(repository):
    # Created out of date order so purchase date, not inventory ID, decides.
    latest = add(repository, "Consigned", price="19.80", bought="10/05/2026")
    dear = add(repository, "Consigned", price="23.40", bought="09/01/2026")
    cheap = add(repository, "Consigned", price="19.80", bought="09/15/2026")

    result, _ = compute(
        repository, [listing("L-1", amount="120"), listing("L-2", amount="140")]
    )

    assert linked(result) == {"L-2": (dear, None), "L-1": (cheap, None)}
    assert result.unlisted_units == [latest] and result.held == []


def test_an_unreadable_purchase_date_holds_a_group_with_a_unit_left_over(repository):
    add(repository, "Consigned")
    unknown = add(repository, "Consigned")
    set_field(repository, unknown, "purchase_date", "unsure")

    result, _ = compute(repository, [listing("L-1")])

    assert result.linked == []
    assert "purchase date is unreadable" in result.held[0]["reason"]


def test_a_floor_override_counts_as_the_floor(repository):
    first = add(repository, "Consigned", price="23.40")
    second = add(repository, "Consigned", price="19.80")
    set_field(repository, first, "floor_override", Decimal("50.00"))
    set_field(repository, second, "floor_override", Decimal("50.00"))

    result, _ = compute(repository, [listing("L-1")])

    assert linked(result) == {"L-1": (first, None)}


def test_a_mixed_group_pairs_by_type_then_by_ask_and_floor(repository):
    early_inventory = add(repository, "Inventory", price="19.80", bought="09/01/2026")
    add(repository, "Inventory", price="25.00", bought="10/01/2026")
    dear = add(repository, "Consigned", price="23.40", bought="09/10/2026")
    cheap = add(repository, "Consigned", price="19.80", bought="09/12/2026")

    result, _ = compute(
        repository,
        [
            listing("L-1", amount="120"),
            listing("L-2", amount="140"),
            listing("L-3", inventory_type="STANDARD", amount="200"),
        ],
    )

    assert linked(result) == {
        "L-2": (dear, None),
        "L-1": (cheap, None),
        "L-3": (early_inventory, None),
    }


def test_more_listings_than_units_are_held(repository):
    add(repository, "Consigned")

    result, _ = compute(repository, [listing("L-1"), listing("L-2")])

    assert result.linked == []
    assert "2 listings but only 1 units" in result.held[0]["reason"]


def test_style_and_size_formats_follow_linkhistory(repository):
    stussy = add(repository, "Inventory", style="ZZ0013-938", size="2XL")

    result, _ = compute(
        repository, [listing("L-1", inventory_type="STANDARD", style="ZZ0013938", size="XXL")]
    )

    assert linked(result) == {"L-1": (stussy, None)}


def test_listings_without_a_style_or_a_unit_are_reported(repository):
    add(repository, "Consigned")

    result, _ = compute(repository, [listing("L-1", style=""), listing("L-2", size="8")])

    assert result.linked == []
    assert {e["listing_id"]: e["reason"] for e in result.unmatched} == {
        "L-1": "StockX gives no style code",
        "L-2": "no Pending, Inventory or Consigned unit with this style code and size",
    }


@pytest.mark.parametrize("status", ["On Hold", "Personal", "Sold"])
def test_only_pending_inventory_and_consigned_units_can_link(repository, status):
    add(repository, status)

    result, _ = compute(repository, [listing("L-1")])

    assert result.linked == [] and len(result.unmatched) == 1


def test_units_without_a_sheet_row_are_skipped(repository):
    missing = add(repository, "Consigned")

    result, _ = compute(repository, [listing("L-1")], sheet_ids=set())

    assert result.linked == [] and result.not_in_sheet == [missing]


def test_an_existing_link_is_kept_and_its_unit_is_not_reused(repository):
    first = add(repository, "Consigned")
    add(repository, "Consigned")
    set_field(repository, first, "stockx_listing_id", "L-1")

    result, _ = compute(repository, [listing("L-1"), listing("L-2")])

    assert [e["inventory_id"] for e in result.already_linked] == [first]
    assert linked(result)["L-2"][0] != first


def test_old_links_are_kept_while_sold_or_unreadable_and_cleared_when_gone(repository):
    sold = add(repository, "Consigned", size="8")
    unreadable = add(repository, "Consigned", size="9")
    gone = add(repository, "Consigned", size="10")
    set_field(repository, sold, "stockx_listing_id", "OLD-sold")
    set_field(repository, unreadable, "stockx_listing_id", "OLD-unknown")
    set_field(repository, gone, "stockx_listing_id", "OLD-gone")

    result, changes = compute(
        repository,
        [listing("L-8", size="8"), listing("L-10", size="10")],
        old_statuses={"OLD-sold": "MATCHED", "OLD-unknown": None, "OLD-gone": "DELETED"},
    )

    assert [e["inventory_id"] for e in result.awaiting_sale_sync] == [sold]
    assert [e["inventory_id"] for e in result.stale_check_failed] == [unreadable]
    assert [e["inventory_id"] for e in result.unlinked_stale] == [gone]
    # The relink replaces the old ID in one change; the sold unit is not reused.
    assert changes == {gone: [FieldChange("stockx_listing_id", "OLD-gone", "L-10")]}
    assert [e["listing_id"] for e in result.unmatched] == ["L-8"]


def test_apply_saves_links_fills_the_sheet_and_a_rerun_finds_nothing(repository):
    consigned = add(repository, "Consigned")
    sheet = FakeSheet(sheet_rows(repository))
    reader = FakeReader(active=[listing("L-1")])

    preview = link_stockx_listings(reader=reader, sheet=sheet, repository=repository)
    assert linked(preview) == {"L-1": (consigned, None)}
    assert units(repository)[consigned].stockx_listing_id is None and sheet.batch_updates == []

    result = link_stockx_listings(apply=True, reader=reader, sheet=sheet, repository=repository)

    assert result.applied and units(repository)[consigned].stockx_listing_id == "L-1"
    assert result.sheet.cells_written == 1 and result.sheet_repair.cells_written == 1
    assert sheet.rows[1][LISTING_COLUMN] == "L-1"
    rerun = link_stockx_listings(reader=reader, sheet=sheet, repository=repository)
    assert rerun.linked == [] and len(rerun.already_linked) == 1


def test_apply_blanks_the_sheet_cell_of_a_cleared_link(repository):
    gone = add(repository, "Consigned")
    set_field(repository, gone, "stockx_listing_id", "OLD-1")
    sheet = FakeSheet(sheet_rows(repository, {gone: "OLD-1"}))
    reader = FakeReader(active=[], single={"OLD-1": {"listingId": "OLD-1", "status": "DELETED"}})

    result = link_stockx_listings(apply=True, reader=reader, sheet=sheet, repository=repository)

    assert [e["inventory_id"] for e in result.unlinked_stale] == [gone]
    assert units(repository)[gone].stockx_listing_id is None
    assert sheet.rows[1][LISTING_COLUMN] == ""


def test_manual_link_previews_then_moves_the_listing_on_confirm(repository):
    holder = add(repository, "Consigned", price="23.40")
    target = add(repository, "Consigned", price="19.80")
    set_field(repository, holder, "stockx_listing_id", "L-1")
    sheet = FakeSheet(sheet_rows(repository, {holder: "L-1"}))
    reader = FakeReader(single={"L-1": listing("L-1")})

    preview = link_listing_manually("L-1", target.lower(), reader=reader, sheet=sheet, repository=repository)
    assert preview.moved_from == holder and not preview.applied
    assert units(repository)[holder].stockx_listing_id == "L-1"

    result = link_listing_manually("L-1", target, apply=True, reader=reader, sheet=sheet, repository=repository)

    assert result.applied
    assert units(repository)[holder].stockx_listing_id is None
    assert units(repository)[target].stockx_listing_id == "L-1"
    assert sheet.rows[1][LISTING_COLUMN] == "" and sheet.rows[2][LISTING_COLUMN] == "L-1"


@pytest.mark.parametrize(
    "item, status, message",
    [
        (listing("L-1", size="8"), "Consigned", "Sizes differ"),
        (listing("L-1", style="ZZ0001-903"), "Consigned", "Style codes differ"),
        (listing("L-1", status="INACTIVE"), "Consigned", "not ACTIVE"),
        (listing("L-1"), "Sold", "only Pending, Inventory or Consigned"),
    ],
)
def test_manual_link_refuses_a_listing_that_does_not_fit(repository, item, status, message):
    inventory_id = add(repository, status)
    sheet = FakeSheet(sheet_rows(repository))

    with pytest.raises(ValueError, match=message):
        link_listing_manually(
            "L-1", inventory_id, apply=True, reader=FakeReader(single={"L-1": item}),
            sheet=sheet, repository=repository,
        )

    assert units(repository)[inventory_id].stockx_listing_id is None
    assert sheet.batch_updates == []


def test_a_live_listing_on_a_unit_that_is_not_for_sale_is_reported(repository):
    sold = add(repository, "Sold")
    set_field(repository, sold, "stockx_listing_id", "L-1")
    add(repository, "Consigned")

    result, changes = compute(repository, [listing("L-1")])

    assert [e["inventory_id"] for e in result.on_unavailable_units] == [sold]
    assert result.already_linked == [] and result.linked == [] and changes == {}
    add(repository, "Sold")
    candidates = repository.list_listing_candidates({"L-1"})
    assert [u.inventory_id for u in candidates if u.status == "Sold"] == [sold]


def test_the_sheet_shorthand_for_a_two_size_item_links(repository):
    vest = add(repository, "Pending", style="ZZ0017-910", size="2/3XL")

    result, _ = compute(
        repository, [listing("L-1", inventory_type="STANDARD", style="ZZ0017-910", size="XXL/XXXL")]
    )

    assert linked(result) == {"L-1": (vest, "Inventory")}


def test_a_blank_or_unknown_old_listing_status_keeps_the_link(repository):
    blank = add(repository, "Consigned", size="8")
    unknown = add(repository, "Consigned", size="9")
    set_field(repository, blank, "stockx_listing_id", "OLD-blank")
    set_field(repository, unknown, "stockx_listing_id", "OLD-odd")

    result, changes = compute(repository, [], old_statuses={"OLD-blank": "", "OLD-odd": "ON_REVIEW"})

    assert sorted(e["inventory_id"] for e in result.stale_check_failed) == sorted([blank, unknown])
    assert result.unlinked_stale == [] and changes == {}


def test_a_no_from_may_write_right_before_saving_saves_nothing(repository):
    consigned = add(repository, "Consigned")
    sheet = FakeSheet(sheet_rows(repository))
    reader = FakeReader(active=[listing("L-1")])

    result = link_stockx_listings(
        apply=True, reader=reader, sheet=sheet, repository=repository,
        may_write=lambda: "the repricer was stopped during the run",
    )

    assert not result.applied and result.writes_skipped == "the repricer was stopped during the run"
    assert units(repository)[consigned].stockx_listing_id is None and sheet.batch_updates == []
    # The links it would have made are still reported.
    assert linked(result) == {"L-1": (consigned, None)}


def test_a_unit_on_identity_hold_is_never_linked(repository):
    held = add(repository, "Consigned")
    set_field(repository, held, "identity_hold", "on another shoe's row")

    result, changes = compute(repository, [listing("L-1")])

    assert changes == {} and [e["listing_id"] for e in result.unmatched] == ["L-1"]
