from decimal import Decimal

from hypothesis import given, strategies as st

from services.inventory_repository import InventoryUnit
from services.repricer_fees import (
    Floor,
    check_listing_payout,
    floor_for,
    min_ask,
    payout_for_ask,
    payout_is_safe,
)
from services.stockx_selling import ListingPayout
from scripts.check_fees import compare_sale, report


def unit(total_cost="85.00", floor_override=None, blocked=False, reason=None) -> InventoryUnit:
    return InventoryUnit(
        inventory_id="INV-000001", location="S2", purchase_date="09/01/2026", item_type="Footwear",
        style_code="ZZ0001-903", product_name="ModelA Low", size="10",
        price_paid=Decimal("75.22"),
        total_cost=None if total_cost is None else Decimal(total_cost),
        status="Inventory", source_identifier="", stockx_product_id="", stockx_variant_id="",
        sheet_row=None, sheet_sync_status="synced", sheet_sync_error=None, source_message_id=None,
        created_at="", updated_at="", sheet_synced_at=None,
        floor_override=None if floor_override is None else Decimal(floor_override),
        repricer_blocked=blocked, repricer_block_reason=reason,
    )


def test_a_90_ask_on_an_85_cost_standard_pair_pays_74_10():
    assert payout_for_ask(Decimal("90"), "STANDARD") == Decimal("74.10")
    assert not payout_is_safe(Decimal("74.10"), floor_for(unit("85.00")))


def test_the_seller_fee_is_at_least_7_dollars_below_an_87_50_ask():
    # 8% of $60 is $4.80, so the $7 minimum applies: 60 - 7 - 1.80 - 6.
    assert payout_for_ask(Decimal("60"), "STANDARD") == Decimal("45.20")
    # From $87.50 up, 8% is at least $7: 100 - 8 - 3.
    assert payout_for_ask(Decimal("100"), "FLEX") == Decimal("89.00")


def test_unknown_types_and_unusable_asks_have_no_payout():
    assert payout_for_ask(Decimal("100"), "DIRECT") is None
    assert payout_for_ask(Decimal("0"), "FLEX") is None
    assert payout_for_ask(Decimal("NaN"), "FLEX") is None


def test_min_ask_is_the_lowest_whole_dollar_paying_more_than_cost():
    result = min_ask(unit("85.00"), "STANDARD")
    # 102 pays 84.78 (not above 85); 103 pays 85.67.
    assert result.ask == Decimal("103") and result.payout == Decimal("85.67")
    assert payout_for_ask(Decimal("102"), "STANDARD") == Decimal("84.78")


def test_flex_has_no_shipping_so_its_min_ask_is_lower():
    assert min_ask(unit("85.00"), "FLEX").ask == Decimal("96")


def test_a_floor_override_replaces_cost_and_may_be_met_exactly():
    # 100 Flex pays exactly 89.00: allowed for an override, not for a cost.
    assert min_ask(unit("40.00", floor_override="89.00"), "FLEX").ask == Decimal("100")
    assert min_ask(unit("89.00"), "FLEX").ask == Decimal("101")
    # An override below cost deliberately allows a loss.
    assert min_ask(unit("85.00", floor_override="50.00"), "FLEX").ask < min_ask(unit("85.00"), "FLEX").ask


def test_cheap_pairs_pay_the_7_dollar_minimum_in_the_min_ask():
    # Cost $30 Standard: 44 pays 44 - 7 - 1.32 - 6 = 29.68; 45 pays 30.65.
    assert min_ask(unit("30.00"), "STANDARD").ask == Decimal("45")


def test_no_usable_floor_means_hold_never_zero():
    assert min_ask(unit(None), "FLEX").hold_reason == "no usable Total Cost"
    assert min_ask(unit("0"), "FLEX").hold_reason == "no usable Total Cost"
    assert min_ask(unit("85.00", blocked=True, reason="cost cell blank"), "FLEX").hold_reason == "blocked: cost cell blank"
    assert min_ask(unit("85.00", floor_override="0"), "FLEX").hold_reason == "floor_override is not above $0"
    held = min_ask(unit("85.00"), "DIRECT")
    assert held.ask is None and "DIRECT" in held.hold_reason


def stockx_payout(total, currency="CAD") -> ListingPayout:
    return ListingPayout(
        total_payout=None if total is None else Decimal(total), sale_price=None,
        total_adjustments=None, currency_code=currency, adjustments=(),
    )


def test_a_payout_within_a_few_cents_matches():
    # Conversion noise: StockX paid 2 cents less than the formula.
    check = check_listing_payout(Decimal("150"), "STANDARD", stockx_payout("127.48"))
    assert check.status == "match" and not check.holds and check.gap == Decimal("0.02")


def test_a_fee_change_is_a_mismatch_that_holds_the_listing():
    # StockX moved to a 9% seller fee: $150 pays $126.00, the 8% formula says $127.50.
    check = check_listing_payout(Decimal("150"), "STANDARD", stockx_payout("126.00"))
    assert check.status == "mismatch" and check.holds
    assert check.gap == Decimal("1.50")
    assert check.note == "fees may have changed: StockX $126.00 vs formula $127.50 at $150"


def test_no_stockx_payout_uses_the_formula():
    for payout in (None, stockx_payout(None), stockx_payout("127.50", currency="USD")):
        check = check_listing_payout(Decimal("150"), "STANDARD", payout)
        assert check.status == "no_payout" and not check.holds
        assert check.formula == Decimal("127.50")
    assert "USD" in check.note


def test_an_unknown_type_has_no_fee_model_and_holds():
    check = check_listing_payout(Decimal("150"), "DIRECT", stockx_payout("130.00"))
    assert check.status == "no_fee_model" and check.holds


money = st.decimals(min_value=Decimal("0.01"), max_value=Decimal("5000"), places=2)


@given(cost=money, override=st.one_of(st.none(), money), kind=st.sampled_from(["STANDARD", "FLEX"]))
def test_min_ask_is_always_safe_and_one_dollar_less_never_is(cost, override, kind):
    result = min_ask(unit(str(cost), floor_override=None if override is None else str(override)), kind)
    floor = Floor(override or cost, is_override=override is not None)

    assert result.ask is not None and result.ask == result.ask.to_integral_value()
    assert payout_is_safe(payout_for_ask(result.ask, kind), floor)
    if result.ask > 1:
        assert not payout_is_safe(payout_for_ask(result.ask - 1, kind), floor)


@given(ask=st.integers(min_value=1, max_value=10000), kind=st.sampled_from(["STANDARD", "FLEX"]))
def test_a_higher_ask_never_pays_less(ask, kind):
    assert payout_for_ask(Decimal(ask + 1), kind) > payout_for_ask(Decimal(ask), kind)


def csv_row(**overrides) -> dict:
    row = {
        "Order Number": "04-ABC", "Invoice Date": "2026-10-01 12:00:00 +00",
        "Listing Price (Local)": "200", "Listing Currency": "CAD",
        "Seller Fee (Local)": "16", "Payment Processing Fee (Local)": "6", "Shipping Fee (Local)": "6",
        "Tax 1 Amount (Local)": "0.00", "Tax 2 Amount (Local)": "0.00", "Tax 3 Amount (Local)": "0.00",
        "Invoice Total (Local)": "172.00", "Invoice Total Currency": "CAD",
    }
    return {**row, **overrides}


def test_fee_check_flags_a_sale_that_paid_less_than_the_formula():
    exact = compare_sale(csv_row())
    short = compare_sale(csv_row(**{"Order Number": "04-OLD", "Seller Fee (Local)": "17", "Invoice Total (Local)": "171.00"}))
    direct = compare_sale(csv_row(**{"Order Number": "06-DIR"}))

    assert exact["optimism"] == 0 and short["optimism"] == Decimal("1.00")
    assert direct["skipped"] == "no fee model for DIRECT"
    text = report([exact, short, direct])
    assert "skipped: 1 no fee model for DIRECT" in text
    assert "04-OLD 2026 STANDARD ask $200.00: formula $172.00 vs paid $171.00 (+$1.00)" in text


def test_fee_check_infers_the_type_of_old_numeric_orders_from_shipping():
    assert compare_sale(csv_row(**{"Order Number": "00000001-00000002"}))["type"] == "STANDARD"
    flex = compare_sale(csv_row(**{"Order Number": "00000001-00000002", "Shipping Fee (Local)": ""}))
    assert flex["type"] == "FLEX" and flex["inferred"]
