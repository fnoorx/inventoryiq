from datetime import date
from decimal import Decimal
from itertools import permutations
from random import Random

import pytest

from services.inventory_repository import FieldChange, InventoryRepository, InventoryUnitInput
from services.stockx_selling import StockxReadError
from services.stockx_history_link import choose_pairing, compute_history_links, link_stockx_history, sync_other_order_numbers
from services.stockx_order_sheet_sync import sync_stockx_payout_ready_orders


HEADERS = [
    "Location", "Purchase Date", "Sale Date", "Status", "Platform", "Item Type", "Style Code",
    "Product Name", "Size", "Price Paid", "Total Cost", "Payout", "Profit", "Margin", "Notes",
    "Inventory ID", "Floor Override", "Order Number", "StockX Listing ID",
]


def row(inventory_id, *, sale_date="10/10/2018", platform="StockX Flex", payout="$ 101.10",
        style="ZZ0006-904", size="8", status="Sold"):
    return [
        "S2", "09/22/2018", sale_date, status, platform, "Footwear", style, "TEST TRAINER", size,
        "50.00", "56.50", payout, "", "", "", inventory_id, "", "", "",
    ]


def order(number, *, created="2018-10-10T14:00:00Z", inventory_type="FLEX", payout="101.10",
          style="ZZ0006-904", size="8", listing_id=None):
    data = {
        "orderNumber": number,
        "createdAt": created,
        "inventoryType": inventory_type,
        "product": {"styleId": style, "productName": "Test Trainer"},
        "variant": {"variantValue": size},
        "payout": {"totalPayout": payout},
    }
    if listing_id:
        data["listingId"] = listing_id
    return data


class FakeSheet:
    def __init__(self, rows):
        self.rows = [list(r) for r in rows]
        self.batch_updates = []

    def get_all_values(self):
        return [list(r) for r in self.rows]

    def col_values(self, column):
        return [r[column - 1] if len(r) >= column else "" for r in self.rows]

    def batch_update(self, updates, **options):
        self.batch_updates.append(updates)
        for update in updates:
            letters = "".join(c for c in update["range"] if c.isalpha())
            number = int("".join(c for c in update["range"] if c.isdigit()))
            column = 0
            for c in letters:
                column = column * 26 + ord(c) - 64
            target = self.rows[number - 1]
            while len(target) < column:
                target.append("")
            target[column - 1] = update["values"][0][0]


class FakeReader:
    def __init__(self, history=(), active=(), details=None, completed=(), completed_error=None):
        self.history = list(history)
        self.active = list(active)
        self.details = details or {}
        self.completed = list(completed)
        self.completed_error = completed_error
        self.requests_made = 0
        self.calls = []

    def listing_items(self, statuses):
        self.requests_made += 1
        self.calls.append(("/selling/listings", {"listingStatuses": statuses}))
        if self.completed_error:
            raise self.completed_error
        return self.completed

    def orders(self, path, params):
        self.requests_made += 1
        self.calls.append((path, dict(params)))
        if path.endswith("/history"):
            return [o for o in self.history if params["fromDate"] <= o["createdAt"][:10] <= params["toDate"]]
        return self.active if params["orderStatus"] == "PAYOUTPENDING" else []

    def order(self, number):
        self.requests_made += 1
        return self.details[number]


def unit(repository, inventory_id_suffix, status="Sold"):
    item, _ = repository.create_unit(
        InventoryUnitInput(
            location="S2", purchase_date="09/22/2018", item_type="Footwear",
            style_code="ZZ0006-904", product_name="TEST TRAINER", size="8",
            status=status, price_paid=50.00,
        ),
        source_message_id=f"add-{inventory_id_suffix}",
    )
    return item


@pytest.fixture
def repository(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    for suffix in range(1, 4):
        unit(repository, suffix)
    return repository


def units(repository):
    return {u.inventory_id: u for u in repository.list_units()}


def test_payout_index_keeps_both_boundaries_without_rounding_outliers(repository, monkeypatch):
    from services import stockx_history_link

    rows = [HEADERS, row("INV-000001", payout="101.09"), row("INV-000002", payout="101.11"),
            row("INV-000003", payout="101.1101")]
    checked = []
    original = stockx_history_link.row_matches_order

    def check(candidate, *args):
        checked.append(candidate[15])
        return original(candidate, *args)

    monkeypatch.setattr(stockx_history_link, "row_matches_order", check)
    result, changes = compute_history_links([order("A")], rows, units(repository))
    assert changes == {} and result.ambiguous[0]["inventory_ids"] == ["INV-000001", "INV-000002"]
    assert sorted(checked) == ["INV-000001", "INV-000002"]


def test_pairing_agrees_with_exhaustive_search_on_small_groups():
    rng = Random(2018)
    for n in range(1, 6):
        keys = list("abcde"[:n])
        for _ in range(40):
            candidates = {o: {k for k in keys if rng.randrange(3)} for o in keys}
            scores = {(o, k): (Decimal(rng.randrange(3)) / 100, rng.randrange(2))
                      for o in keys for k in candidates[o]}
            orders = sorted(keys, key=lambda o: (len(candidates[o]), o))
            possible = []
            for assignment in permutations(keys):
                pairs = list(zip(orders, assignment))
                if all(pair in scores for pair in pairs):
                    cost, days = zip(*(scores[pair] for pair in pairs))
                    possible.append(((sum(cost), sum(days)), pairs))
            possible.sort()
            expected = (None, None)
            if len(possible) == 1:
                expected = possible[0][1], "only"
            elif possible and possible[0][0] != possible[1][0]:
                expected = possible[0][1], "closest"
            assert choose_pairing(set(keys), set(keys), candidates, lambda o, k: scores[o, k]) == expected


def test_dense_pairing_scores_each_edge_once():
    keys = set("abcdefgh")
    candidates = {k: keys if k != "a" else keys - {"b"} for k in keys}
    checked = set()

    def fit(order, key):
        assert (order, key) not in checked
        checked.add((order, key))
        return Decimal(order != key), 0

    pairs, how = choose_pairing(keys, keys, candidates, fit)
    assert how == "closest" and dict(pairs) == {k: k for k in keys}


def test_an_order_links_only_when_every_value_matches_one_sold_row(repository):
    rows = [
        HEADERS,
        row("INV-000001", payout="$ 101.10"),
        row("INV-000002", payout="$ 120.00"),
        row("INV-000003", sale_date="2018-10-08", payout="$ 101.10"),
    ]

    result, changes = compute_history_links(
        [order("01-AAA", listing_id="L-1")], rows, units(repository)
    )

    assert [(e["inventory_id"], e["row"]) for e in result.linked] == [("INV-000001", 2)]
    assert {c.field: c.new_value for c in changes["INV-000001"]} == {
        "order_number": "01-AAA",
        "stockx_listing_id": "L-1",
    }


@pytest.mark.parametrize(
    "mismatch",
    [
        {"platform": "StockX"},
        {"payout": "$ 101.08"},
        {"size": "8.5"},
        {"style": "ZZ0006-905"},
        {"sale_date": "10/12/2018"},
        {"status": "Consigned"},
    ],
)
def test_any_differing_value_means_no_match(repository, mismatch):
    result, changes = compute_history_links(
        [order("01-AAA")], [HEADERS, row("INV-000001", **mismatch)], units(repository)
    )

    assert changes == {}
    assert result.unmatched[0]["reason"] == "no Sold row matches"


def test_two_identical_sold_rows_are_ambiguous_not_guessed(repository):
    rows = [HEADERS, row("INV-000001"), row("INV-000002")]

    result, changes = compute_history_links([order("01-AAA")], rows, units(repository))

    assert changes == {}
    assert result.ambiguous[0]["inventory_ids"] == ["INV-000001", "INV-000002"]


def test_two_orders_matching_one_row_are_both_ambiguous(repository):
    result, changes = compute_history_links(
        [order("01-AAA"), order("01-BBB")], [HEADERS, row("INV-000001")], units(repository)
    )

    assert changes == {}
    assert {e["order_number"] for e in result.ambiguous} == {"01-AAA", "01-BBB"}
    assert result.ambiguous[0]["other_orders"] in (["01-AAA"], ["01-BBB"])


def test_slash_style_codes_and_iso_dates_still_match(repository):
    rows = [HEADERS, row("INV-000001", style="ZZ0002-910 / ZZ0006-904", sale_date="2018-10-10")]

    result, _ = compute_history_links([order("01-AAA")], rows, units(repository))

    assert len(result.linked) == 1


def test_an_order_missing_its_payout_is_reported(repository):
    result, changes = compute_history_links(
        [order("01-AAA", payout=None)], [HEADERS, row("INV-000001")], units(repository)
    )

    assert changes == {}
    assert result.unmatched[0]["reason"] == "order is missing payout"


def test_preview_saves_nothing_and_apply_saves_links_and_fills_the_sheet(repository):
    sheet = FakeSheet([HEADERS, row("INV-000001"), row("INV-000002", payout="$ 99.00")])
    reader = FakeReader(history=[order("01-AAA", listing_id="L-1")])

    preview = link_stockx_history(sheet=sheet, repository=repository, reader=reader, today=date(2018, 10, 10))
    assert len(preview.linked) == 1 and not preview.applied
    assert repository.get("INV-000001").order_number is None
    assert sheet.batch_updates == []

    applied = link_stockx_history(
        apply=True, sheet=sheet, repository=repository,
        reader=FakeReader(history=[order("01-AAA", listing_id="L-1")]), today=date(2018, 10, 10),
    )

    item = repository.get("INV-000001")
    assert (item.order_number, item.stockx_listing_id) == ("01-AAA", "L-1")
    assert applied.sheet_cells_written == 2
    assert sheet.rows[1][17:19] == ["01-AAA", "L-1"]
    assert {r["source"] for r in repository.list_audit("INV-000001")} == {"stockx_history"}
    assert applied.sold_without_order == ["INV-000002", "INV-000003"]

    again = link_stockx_history(
        apply=True, sheet=sheet, repository=repository,
        reader=FakeReader(history=[order("01-AAA")]), today=date(2018, 10, 10),
    )
    assert (again.already_linked, again.linked, again.sheet_cells_written) == (1, [], 0)


def test_missing_sheet_columns_are_reported_and_links_still_saved(repository):
    sheet = FakeSheet([HEADERS[:-2], row("INV-000001")[:-2]])

    result = link_stockx_history(
        apply=True, sheet=sheet, repository=repository,
        reader=FakeReader(history=[order("01-AAA")]), today=date(2018, 10, 10),
    )

    assert repository.get("INV-000001").order_number == "01-AAA"
    assert result.sheet_columns_missing == ["Order Number"]
    # Not written, so it stays pending and the next sync writes it once the column exists.
    assert repository.get("INV-000001").sheet_pending_fields == "order_number"


def test_history_is_read_in_30_day_windows_plus_active_orders_and_details(repository):
    reader = FakeReader(
        history=[order("01-OLD", created="2018-09-23T10:00:00Z", payout=None)],
        active=[order("01-NEW")],
        details={"01-OLD": order("01-OLD", created="2018-09-23T10:00:00Z")},
    )

    link_stockx_history(sheet=FakeSheet([HEADERS]), repository=repository, reader=reader,
                        today=date(2018, 11, 30))

    windows = [(p["fromDate"], p["toDate"]) for path, p in reader.calls if path.endswith("/history")]
    assert windows == [("2018-09-22", "2018-10-21"), ("2018-10-22", "2018-11-20"), ("2018-11-21", "2018-11-30")]
    assert reader.requests_made == len(reader.calls) + 1  # one detail read for the order missing its payout


def test_history_skips_detail_only_for_orders_already_linked(repository):
    repository.record_sale_order("INV-000001", "linked")
    reader = FakeReader(active=[order("linked", payout=None), order("new", payout=None)],
                        details={"new": order("new")})
    result = link_stockx_history(sheet=FakeSheet([HEADERS, row("INV-000002")]),
                                 repository=repository, reader=reader, today=date(2018, 11, 30))
    assert result.already_linked == 1
    assert [entry["order_number"] for entry in result.linked] == ["new"]
    assert reader.requests_made == len(reader.calls) + 1


def test_record_sale_order_never_overwrites_or_duplicates(repository):
    assert repository.record_sale_order("INV-000001", "01-AAA") is True
    assert repository.record_sale_order("INV-000001", "01-AAA") is True
    assert repository.record_sale_order("INV-000001", "01-BBB") is False
    assert repository.record_sale_order("INV-000002", "01-AAA") is False
    assert repository.get("INV-000001").order_number == "01-AAA"
    assert repository.get("INV-000002").order_number is None


def test_sold_item_sync_saves_the_order_on_the_unit_and_in_the_sheet(tmp_path):
    repository = InventoryRepository(tmp_path / "inventory.db")
    unit(repository, 1, status="Inventory")
    sheet = FakeSheet([HEADERS, row("INV-000001", sale_date="", platform="", payout="", status="Inventory")])

    sync_stockx_payout_ready_orders(
        sheet=sheet,
        orders=[order("01-AAA")],
        database_path=repository.database_path,
        inventory_repository=repository,
    )

    assert repository.get("INV-000001").order_number == "01-AAA"
    assert sheet.rows[1][17] == "01-AAA"
    assert {u["range"]: u["values"][0][0] for u in sheet.batch_updates[0]} == {
        "C2": "10/10/2018", "D2": "Sold", "E2": "StockX Flex", "L2": "101.10", "R2": "01-AAA",
    }
    assert repository.get("INV-000001").sheet_pending_fields is None


def test_an_identical_second_sale_links_to_the_remaining_unlinked_unit(repository):
    repository.record_sale_order("INV-000001", "01-AAA")
    rows = [HEADERS, row("INV-000001"), row("INV-000002")]

    result, changes = compute_history_links(
        [order("01-AAA"), order("01-BBB")], rows, units(repository)
    )

    assert result.already_linked == 1
    assert [(e["order_number"], e["inventory_id"]) for e in result.linked] == [("01-BBB", "INV-000002")]


def sold_listing(listing_id, order_number):
    return {"listingId": listing_id, "status": "COMPLETED", "order": {"orderNumber": order_number}}


def run_apply(repository, sheet, reader):
    return link_stockx_history(
        apply=True, sheet=sheet, repository=repository, reader=reader, today=date(2018, 10, 10)
    )


def test_listing_ids_missing_from_orders_are_found_in_sold_listings(repository):
    sheet = FakeSheet([HEADERS, row("INV-000001")])
    reader = FakeReader(
        history=[order("01-AAA")],
        completed=[sold_listing("L-9", "01-AAA"), sold_listing("L-8", "01-ZZZ")],
    )

    result = run_apply(repository, sheet, reader)

    item = repository.get("INV-000001")
    assert (item.order_number, item.stockx_listing_id) == ("01-AAA", "L-9")
    assert (result.listing_ids_from_orders, result.listing_ids_from_listings) == (0, 1)
    assert ("/selling/listings", {"listingStatuses": "MATCHED,COMPLETED"}) in reader.calls
    assert sheet.rows[1][17:19] == ["01-AAA", "L-9"]


def test_an_order_with_two_listings_or_a_taken_listing_id_is_not_guessed(repository):
    repository.record_sale_order("INV-000002", "01-OLD")
    repository.apply_field_changes(
        {"INV-000003": [FieldChange("stockx_listing_id", None, "L-TAKEN")]},
        source="test",
    )
    sheet = FakeSheet([HEADERS, row("INV-000001")])
    reader = FakeReader(
        history=[order("01-AAA")],
        completed=[
            sold_listing("L-1", "01-AAA"),
            sold_listing("L-2", "01-AAA"),
            sold_listing("L-TAKEN", "01-OLD"),
        ],
    )

    result = run_apply(repository, sheet, reader)

    assert result.listing_ids_from_listings == 0
    assert repository.get("INV-000001").stockx_listing_id is None
    assert repository.get("INV-000002").stockx_listing_id is None


def test_a_failed_listing_read_still_saves_the_order_links(repository):
    reader = FakeReader(history=[order("01-AAA")], completed_error=StockxReadError("HTTP 400"))

    result = run_apply(repository, FakeSheet([HEADERS, row("INV-000001")]), reader)

    assert repository.get("INV-000001").order_number == "01-AAA"
    assert result.listing_lookup_error == "HTTP 400"


def test_units_linked_earlier_get_their_listing_ids_on_a_later_run(repository):
    repository.record_sale_order("INV-000001", "01-AAA")
    reader = FakeReader(history=[order("01-AAA")], completed=[sold_listing("L-9", "01-AAA")])

    result = run_apply(repository, FakeSheet([HEADERS, row("INV-000001")]), reader)

    assert result.already_linked == 1
    assert repository.get("INV-000001").stockx_listing_id == "L-9"


def test_no_listing_read_when_every_linked_unit_has_a_listing_id(repository):
    reader = FakeReader(history=[order("01-AAA", listing_id="L-1")])

    run_apply(repository, FakeSheet([HEADERS, row("INV-000001")]), reader)

    assert all(path != "/selling/listings" for path, _ in reader.calls)


def test_a_one_day_and_one_cent_difference_still_links(repository):
    rows = [HEADERS, row("INV-000001", sale_date="10/9/2018", payout="$ 101.09")]

    result, changes = compute_history_links([order("01-AAA")], rows, units(repository))

    assert [e["inventory_id"] for e in result.linked] == ["INV-000001"]


@pytest.mark.parametrize("sheet_platform", ["StockX DFS", "StockX Direct", " stockx  dfs "])
def test_stockx_direct_orders_match_rows_labelled_dfs(repository, sheet_platform):
    rows = [HEADERS, row("INV-000001", platform=sheet_platform)]

    result, _ = compute_history_links(
        [order("06-AAA", inventory_type="DIRECT")], rows, units(repository)
    )

    assert result.linked[0]["platform"] == "StockX DFS"
    assert [e["inventory_id"] for e in result.linked] == ["INV-000001"]


def test_identical_pairs_link_by_sale_date_when_the_group_is_closed(repository):
    rows = [HEADERS, row("INV-000002", sale_date="10/11/2018"), row("INV-000001", sale_date="10/10/2018")]
    orders = [order("01-LATE", created="2018-10-11T15:00:00Z"), order("01-EARLY")]

    result, changes = compute_history_links(orders, rows, units(repository))

    assert {e["order_number"]: e["inventory_id"] for e in result.linked} == {
        "01-EARLY": "INV-000001",
        "01-LATE": "INV-000002",
    }
    assert all(e["paired"] for e in result.linked)
    assert result.ambiguous == []


def test_a_group_with_more_units_than_orders_is_not_guessed(repository):
    rows = [HEADERS, row("INV-000001"), row("INV-000002"), row("INV-000003")]

    result, changes = compute_history_links(
        [order("01-AAA"), order("01-BBB")], rows, units(repository)
    )

    assert changes == {}
    assert {e["order_number"] for e in result.ambiguous} == {"01-AAA", "01-BBB"}


OTHER_HEADERS = ["Buyer", "DOP", "DOS", "Status", "Platform", "Style Code", "Item", "Size",
                 "Purchase Price", "Buyers Cut", "Total Cost", "Payout", "Profit", "Paid"]


def other_row(style="ZZ0010-903", size="6.5W", sale_date="2/26/2018", platform="StockX DFS", payout="$ 145.20"):
    return ["Test Buyer", "2/1/2018", sale_date, "Sold", platform, style, "Brand", size,
            "$ 90.00", "", "", payout, "", "TRUE"]


def test_orders_recorded_in_sales_by_other_are_labelled_not_unmatched(repository):
    orders = [
        order("06-OTHER", created="2018-02-26T20:00:00Z", inventory_type="DIRECT",
              style="ZZ0010-903", size="6.5W", payout="145.20"),
        order("06-STORE5", created="2018-02-26T20:00:00Z", inventory_type="DIRECT",
              style="0001Z001-108", size="6.5", payout="160.00"),
    ]

    result, changes = compute_history_links(
        orders, [HEADERS], units(repository), other_rows=[OTHER_HEADERS, other_row()]
    )

    assert changes == {}
    assert [(e["order_number"], e["sales_by_other_row"]) for e in result.sales_by_other] == [("06-OTHER", 2)]
    assert [e["order_number"] for e in result.unmatched] == ["06-STORE5"]


def test_a_sales_by_other_tab_without_its_headers_is_reported(repository):
    result, _ = compute_history_links(
        [order("01-AAA")], [HEADERS], units(repository), other_rows=[["Buyer", "Size"], ["x", "8"]]
    )

    assert "missing column(s): DOS, Platform, Style Code, Payout" in result.sales_by_other_error
    assert len(result.unmatched) == 1


@pytest.mark.parametrize("stockx_style", [None, "N/A"])
def test_an_order_without_a_style_code_matches_on_everything_else(repository, stockx_style):
    rows = [HEADERS, row("INV-000001", style="ZZ0021-910", size="M", payout="$ 220.00"),
            row("INV-000002", style="ZZ0021-910", size="M", payout="$ 210.00")]

    result, changes = compute_history_links(
        [order("01-SET", style=stockx_style, size="M", payout="220.00")], rows, units(repository)
    )

    assert [e["inventory_id"] for e in result.linked] == ["INV-000001"]
    assert result.unmatched == []


@pytest.mark.parametrize("sheet_size", ["", "OS", "O/S", "One Size", "N/A", "1SIZE"])
def test_an_order_without_a_size_matches_only_a_one_size_row(repository, sheet_size):
    rows = [HEADERS, row("INV-000001", style="ZZ0038910", size=sheet_size, payout="$ 70.00"),
            row("INV-000002", style="ZZ0038910", size="M", payout="$ 70.00")]

    result, _ = compute_history_links(
        [order("01-TOTE", style="ZZ0038910", size=None, payout="70.00")], rows, units(repository)
    )

    assert [e["inventory_id"] for e in result.linked] == ["INV-000001"]


def test_an_order_without_a_style_code_is_found_in_sales_by_other(repository):
    result, changes = compute_history_links(
        [order("01-SET", created="2018-02-26T20:00:00Z", inventory_type="DIRECT",
               style=None, size="6.5W", payout="145.20")],
        [HEADERS], units(repository), other_rows=[OTHER_HEADERS, other_row()],
    )

    assert changes == {}
    assert [e["order_number"] for e in result.sales_by_other] == ["01-SET"]
    assert result.unmatched == []


def test_a_group_with_exactly_one_possible_pairing_links(repository):
    # The 2/29 sale fits rows dated 2/28 and 3/1, the 3/1 sale only 3/1.
    rows = [HEADERS, row("INV-000002", sale_date="2/28/2024"), row("INV-000003", sale_date="3/1/2024")]
    orders = [order("01-FEB29", created="2024-02-29T19:00:00Z"), order("01-MAR01", created="2024-03-01T19:00:00Z")]

    result, changes = compute_history_links(orders, rows, units(repository))

    assert {e["order_number"]: e["inventory_id"] for e in result.linked} == {
        "01-FEB29": "INV-000002",
        "01-MAR01": "INV-000003",
    }
    assert result.ambiguous == []


def test_a_group_with_two_possible_pairings_is_not_guessed(repository):
    rows = [HEADERS, row("INV-000001", sale_date="10/10/2018"), row("INV-000002", sale_date="10/10/2018"),
            row("INV-000003", sale_date="10/12/2018")]
    orders = [order("01-AAA"), order("01-BBB"), order("01-CCC", created="2018-10-11T14:00:00Z")]

    result, changes = compute_history_links(orders, rows, units(repository))

    assert changes == {}
    assert {e["order_number"] for e in result.ambiguous} == {"01-AAA", "01-BBB", "01-CCC"}


@pytest.mark.parametrize(
    ("sheet_style", "stockx_style"),
    [("ZZ0013-938", "ZZ0013938"), ("ZZ0022-910", "ZZ0022910/ZZZZZ001-001")],
)
def test_style_codes_match_with_or_without_the_dash(repository, sheet_style, stockx_style):
    rows = [HEADERS, row("INV-000001", style=sheet_style, size="M", payout="$ 88.00")]

    result, _ = compute_history_links(
        [order("01-UV", style=stockx_style, size="M", payout="88.00")], rows, units(repository)
    )

    assert [e["inventory_id"] for e in result.linked] == ["INV-000001"]


def test_a_different_style_code_still_does_not_match_without_dashes(repository):
    rows = [HEADERS, row("INV-000001", style="ZZ0023-925", size="10", payout="$ 155.00")]

    result, changes = compute_history_links(
        [order("01-VARIANT", style="ZZ0023-924/ZZ0034-924", size="10", payout="155.00")], rows, units(repository)
    )

    assert changes == {}


@pytest.mark.parametrize(
    ("sheet_size", "stockx_size", "links"),
    [
        ("2XL", "XXL", True),
        ("XL", "XL / Men's 12-13", True),
        ("L", "L / Men's 11-12", True),
        ("6W", "6W / 4.5M", True),
        ("M", "XL / Men's 12-13", False),
        ("XL", "XXL", False),
        # NOCTA vest: the Sheet's shorthand for the same two sizes.
        ("2/3XL", "XXL/XXXL", True),
        ("2XL", "XXL/XXXL", True),
        ("2/3XL", "XXL", False),
        ("M", "M/L", True),
        ("M/L", "M", False),
    ],
)
def test_sheet_sizes_match_stockx_size_formats(repository, sheet_size, stockx_size, links):
    rows = [HEADERS, row("INV-000001", size=sheet_size)]

    result, _ = compute_history_links([order("01-AAA", size=stockx_size)], rows, units(repository))

    assert bool(result.linked) is links


DUAL_STYLE = "ZZ0035-986/ZZ0036-986"
OTHER_HEADERS_WITH_ORDER = OTHER_HEADERS + ["Order Number"]


def dual_style_order(number, created, payout):
    return order(number, created=created, style=DUAL_STYLE, size="M", payout=payout)


def test_a_partner_sale_takes_the_closest_fit_in_a_group_with_sales_units(repository):
    # Three near-identical sales: two units in Sales, one partner sale in Sales by Other.
    rows = [
        HEADERS,
        row("INV-000001", style=DUAL_STYLE, size="M", sale_date="12/4/2017", payout="$ 190.10"),
        row("INV-000002", style=DUAL_STYLE, size="M", sale_date="12/5/2017", payout="$ 190.11"),
    ]
    other = [OTHER_HEADERS_WITH_ORDER,
             other_row(style=DUAL_STYLE, size="M", sale_date="12/6/2017", platform="StockX Flex", payout="$ 190.11") + [""]]
    orders = [
        dual_style_order("01-A", "2017-12-05T03:00:00Z", "190.10"),
        dual_style_order("01-B", "2017-12-05T04:00:00Z", "190.11"),
        dual_style_order("01-C", "2017-12-06T04:00:00Z", "190.11"),
    ]

    result, changes = compute_history_links(orders, rows, units(repository), other_rows=other)

    assert {e["order_number"]: e["inventory_id"] for e in result.linked} == {"01-A": "INV-000001", "01-B": "INV-000002"}
    assert [(e["order_number"], e["sales_by_other_row"]) for e in result.sales_by_other] == [("01-C", 2)]
    assert {e["match"] for e in result.linked + result.sales_by_other} == {"closest"}
    assert result.other_order_numbers == [(2, "01-C")]
    assert result.ambiguous == []


def test_a_tie_for_closest_fit_is_not_guessed(repository):
    rows = [HEADERS, row("INV-000001", sale_date="10/10/2018"), row("INV-000002", sale_date="10/11/2018")]
    orders = [order("01-AAA", created="2018-10-10T14:00:00Z"), order("01-BBB", created="2018-10-11T14:00:00Z"),
              order("01-CCC", created="2018-10-12T14:00:00Z")]

    result, changes = compute_history_links(orders, rows, units(repository))

    assert changes == {}
    assert len(result.ambiguous) == 3


def test_an_order_number_already_in_sales_by_other_takes_that_sale_out_of_matching(repository):
    other = [OTHER_HEADERS_WITH_ORDER, other_row() + ["06-OTHER"]]
    orders = [
        order("06-OTHER", created="2018-02-26T20:00:00Z", inventory_type="DIRECT", style="ZZ0010-903", size="6.5W", payout="145.20"),
        # Identical sale: the recorded row is no longer a candidate for it.
        order("06-SECOND", created="2018-02-26T21:00:00Z", inventory_type="DIRECT", style="ZZ0010-903", size="6.5W", payout="145.20"),
    ]

    result, changes = compute_history_links(orders, [HEADERS], units(repository), other_rows=other)

    assert result.already_in_sales_by_other == 1
    assert result.sales_by_other == []
    assert [e["order_number"] for e in result.unmatched] == ["06-SECOND"]


def test_apply_fills_the_order_number_in_sales_by_other_once(repository):
    other_sheet = FakeSheet([OTHER_HEADERS_WITH_ORDER, other_row(sale_date="10/5/2018") + [""]])
    reader = lambda: FakeReader(history=[order("06-OTHER", created="2018-10-05T20:00:00Z", inventory_type="DIRECT",
                                                style="ZZ0010-903", size="6.5W", payout="145.20")])

    preview = link_stockx_history(sheet=FakeSheet([HEADERS]), other_sheet=other_sheet, repository=repository,
                                  reader=reader(), today=date(2018, 10, 10))
    assert other_sheet.batch_updates == [] and len(preview.sales_by_other) == 1

    applied = link_stockx_history(apply=True, sheet=FakeSheet([HEADERS]), other_sheet=other_sheet,
                                  repository=repository, reader=reader(), today=date(2018, 10, 10))
    assert applied.other_cells_written == 1
    assert other_sheet.rows[1][-1] == "06-OTHER"

    again = link_stockx_history(apply=True, sheet=FakeSheet([HEADERS]), other_sheet=other_sheet,
                                repository=repository, reader=reader(), today=date(2018, 10, 10))
    assert (again.already_in_sales_by_other, again.other_cells_written) == (1, 0)


def test_a_sales_by_other_row_that_changed_or_was_filled_is_not_written():
    rows_read = [OTHER_HEADERS_WITH_ORDER, other_row() + [""], other_row(size="8W") + [""]]
    sheet = FakeSheet([OTHER_HEADERS_WITH_ORDER, other_row(payout="$ 130.00") + [""], other_row(size="8W") + ["06-TYPED"]])

    written, changed, missing = sync_other_order_numbers(sheet, rows_read, [(2, "06-A"), (3, "06-B")])

    assert (written, changed, missing) == (0, [2, 3], [])
    assert sheet.batch_updates == []


def test_without_an_order_number_column_partner_sales_are_labelled_and_the_column_is_reported(repository):
    other_sheet = FakeSheet([OTHER_HEADERS, other_row(sale_date="10/5/2018")])

    applied = link_stockx_history(
        apply=True, sheet=FakeSheet([HEADERS]), other_sheet=other_sheet, repository=repository, today=date(2018, 10, 10),
        reader=FakeReader(history=[order("06-OTHER", created="2018-10-05T20:00:00Z", inventory_type="DIRECT",
                                         style="ZZ0010-903", size="6.5W", payout="145.20")]),
    )

    assert len(applied.sales_by_other) == 1
    assert applied.other_cells_written == 0
    assert "Order Number (in Sales by Other)" in applied.sheet_columns_missing
