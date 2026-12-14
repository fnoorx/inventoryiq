from dataclasses import replace
from decimal import Decimal

import pytest

from services.repricer_run import preview_repricer
from services.stockx_selling import ListingPayout, StockxBudgetExceeded, StockxReadError
from tests.services.test_repricer_fees import unit
from tests.services.test_repricer_target import listing, market


class FakeReader:
    def __init__(self, listings, market_data, payouts=None, budget=100):
        self.listings, self.market_data_by_key = listings, market_data
        self.payouts = payouts or {}
        self.requests_made, self.budget = 0, budget
        self.payout_reads = []

    def _count(self):
        self.requests_made += 1
        if self.requests_made > self.budget:
            raise StockxBudgetExceeded("request budget of %d used" % self.budget)

    def active_listings(self):
        self._count()
        return self.listings

    def market_data(self, product_id, variant_id):
        self._count()
        value = self.market_data_by_key.get((product_id, variant_id))
        if value is None:
            raise StockxReadError(f"market data for {variant_id} returned 404")
        return value

    def listing_payout(self, listing_id):
        self._count()
        self.payout_reads.append(listing_id)
        value = self.payouts.get(listing_id)
        if isinstance(value, Exception):
            raise value
        return value


class FakeRepository:
    def __init__(self, units):
        self.units = units

    def list_units(self):
        return self.units


def linked(inventory_id, listing_id, cost="50.00", status="Inventory"):
    return replace(unit(cost), inventory_id=inventory_id, stockx_listing_id=listing_id, status=status)


def payout(total):
    return ListingPayout(Decimal(total), None, None, "CAD", ())


def test_preview_lowers_the_leader_holds_the_rest_and_reads_payouts_only_when_lowering():
    listings = [listing("A", "150"), listing("B", "160")]
    units = [linked("INV-000001", "A", cost="50.00"), linked("INV-000002", "B", cost="90.00")]
    # $150 Standard at 8% + 3% + $6 pays $127.50.
    reader = FakeReader(listings, market(standard=("139", "140")), payouts={"A": payout("127.50")})

    result = preview_repricer(reader=reader, repository=FakeRepository(units))

    by_id = {d.listing_id: d for d in result.decisions}
    assert by_id["A"].action == "would_lower" and by_id["A"].proposed == Decimal("139")
    assert by_id["B"].reason == "not_leader"
    assert reader.payout_reads == ["A"]
    assert result.requests_made == 3


@pytest.mark.parametrize("status", ["Sold", "On Hold", "Personal"])
def test_a_live_listing_on_a_unit_that_is_not_for_sale_holds_and_is_flagged(status):
    units = [linked("INV-000001", "A", status=status)]
    reader = FakeReader([listing("A", "150")], market(standard=("139", "140")))

    result = preview_repricer(reader=reader, repository=FakeRepository(units))

    (decision,) = result.decisions
    assert (decision.action, decision.reason, decision.flagged) == ("hold", "unit_not_available", True)
    assert decision.detail == f"live listing on INV-000001, which is {status}"
    assert decision.proposed is None and reader.payout_reads == []


def test_an_unreadable_size_holds_only_that_size():
    listings = [listing("A", "150"), listing("C", "150", variant="V2")]
    units = [linked("INV-000001", "A"), linked("INV-000003", "C")]
    reader = FakeReader(listings, market(standard=("139", "140")), payouts={"A": payout("127.50")})

    result = preview_repricer(reader=reader, repository=FakeRepository(units))

    by_id = {d.listing_id: d for d in result.decisions}
    assert by_id["A"].action == "would_lower"
    assert by_id["C"].reason == "missing_market_data"
    assert result.market_errors == ["P1/V2: market data for V2 returned 404"]


def test_an_unreadable_payout_holds_that_listing():
    reader = FakeReader([listing("A", "150")], market(standard=("139", "140")),
                        payouts={"A": StockxReadError("HTTP 500")})

    result = preview_repricer(reader=reader, repository=FakeRepository([linked("INV-000001", "A")]))

    assert result.decisions[0].reason == "payout_not_checked"
    assert result.payout_errors == ["A: HTTP 500"]


def test_running_out_of_budget_decides_nothing():
    reader = FakeReader([listing("A", "150")], market(standard=("139", "140")), budget=1)

    with pytest.raises(StockxBudgetExceeded):
        preview_repricer(reader=reader, repository=FakeRepository([linked("INV-000001", "A")]))


class FakeIdSheet:
    def __init__(self, *ids):
        self.rows = [["Inventory ID"], *([inventory_id] for inventory_id in ids)]

    def get_all_values(self):
        return [list(row) for row in self.rows]


@pytest.mark.parametrize(("ids", "detail"), [((), "INV-000001 has no Sheet row"),
                                             (("INV-000001", "INV-000001"), "INV-000001 has on 2 Sheet rows")])
def test_a_unit_without_exactly_one_sheet_row_is_never_priced(ids, detail):
    reader = FakeReader([listing("A", "150")], market(standard=("139", "140")))

    result = preview_repricer(
        reader=reader, repository=FakeRepository([linked("INV-000001", "A")]), sheet=FakeIdSheet(*ids),
    )

    (decision,) = result.decisions
    assert (decision.action, decision.reason, decision.flagged) == ("hold", "not_in_sheet", False)
    assert decision.detail == detail


def test_an_unavailable_pairs_ask_still_stops_its_sibling_undercutting_it():
    # A (On Hold, $150) is the seller's lowest ask; B ($160) must not undercut it.
    units = [linked("INV-000001", "A", status="On Hold"), linked("INV-000002", "B")]
    reader = FakeReader([listing("A", "150"), listing("B", "160")], market(standard=("149", "150")))

    result = preview_repricer(reader=reader, repository=FakeRepository(units))

    by_id = {d.listing_id: d.reason for d in result.decisions}
    assert by_id == {"A": "unit_not_available", "B": "already_lowest"}


def test_the_log_record_keeps_cost_payout_and_fee_settings():
    units = [linked("INV-000001", "A")]
    reader = FakeReader([listing("A", "150")], market(standard=("139", "140")), payouts={"A": payout("127.50")})

    (record,) = preview_repricer(reader=reader, repository=FakeRepository(units)).records()

    assert record["total_cost"] == Decimal("50.00") and record["floor_kind"] == "cost"
    # $139 Standard: 139 - 11.12 - 4.17 - 6.00
    assert record["proposed_payout"] == Decimal("117.71")
    assert record["fee_settings"] == "seller 8% min $7.00, processing 3%, shipping $6.00"


def test_a_unit_on_identity_hold_is_never_priced():
    units = [replace(linked("INV-000001", "A"), identity_hold="INV-000001 is on row 9 (X 10); move it")]
    reader = FakeReader([listing("A", "150")], market(standard=("139", "140")))

    (decision,) = preview_repricer(reader=reader, repository=FakeRepository(units)).decisions

    assert (decision.reason, decision.flagged, decision.detail) == (
        "identity_hold", True, "INV-000001 is on row 9 (X 10); move it",
    )
