from dataclasses import replace
from decimal import Decimal

from hypothesis import given, strategies as st

from services.repricer_fees import check_listing_payout, floor_for, payout_for_ask, payout_is_safe
from services.repricer_target import decide_action, decide_targets, needs_payout_check
from services.stockx_selling import Listing, MarketBlock, VariantMarketData
from tests.services.test_repricer_fees import stockx_payout, unit


def listing(listing_id, ask, kind="STANDARD", variant="V1", status="ACTIVE", problems=()) -> Listing:
    return Listing(
        listing_id=listing_id, status=status, amount=None if ask is None else Decimal(ask),
        currency_code="CAD", inventory_type=kind, product_id="P1", variant_id=variant,
        style_code="ZZ0001-903", size="10", product_name="ModelA Low", problems=problems,
    )


def market(standard=(None, None), flex=(None, None), variant="V1", bid=None) -> dict:
    def block(values):
        beat_us, lowest = values
        return MarketBlock(
            beat_us=None if beat_us is None else Decimal(beat_us),
            lowest_ask=None if lowest is None else Decimal(lowest),
        )
    highest_bid = None if bid is None else Decimal(bid)
    return {("P1", variant): VariantMarketData("P1", variant, "CAD", block(standard), block(flex), highest_bid)}


def linked(inventory_id, cost="85.00", bought="09/01/2026", **kw):
    return replace(unit(cost, **kw), inventory_id=inventory_id, purchase_date=bought)


def by_listing(decisions):
    return {d.listing_id: d for d in decisions}


def test_my_own_lowest_ask_holds_the_whole_group_no_price_war():
    # A $150 and B $160; StockX's lowest is A's $150, so beatUS is $149.
    listings = [listing("A", "150"), listing("B", "160")]
    units = {"A": linked("INV-000001"), "B": linked("INV-000002")}

    result = by_listing(decide_targets(listings, units, market(standard=("149", "150"))))

    assert {d.reason for d in result.values()} == {"already_lowest"}
    assert result["B"].my_lowest_ask == Decimal("150")


def test_flex_beat_us_within_a_dollar_of_my_ask_is_stockx_beating_me():
    # My Flex ask is $150; StockX's beatUS of $149.50 is just under it, so nobody else is lower.
    units = {"A": linked("INV-000001", cost="50.00")}

    held = decide_targets([listing("A", "150", kind="FLEX")], units, market(flex=("149.50", None)))
    moved = decide_targets([listing("A", "150", kind="FLEX")], units, market(flex=("148.99", None)))

    assert held[0].reason == "already_lowest"
    assert moved[0].action == "propose" and moved[0].proposed == Decimal("148")


def test_a_competitor_below_me_moves_only_the_leader():
    # Competitor at $140: beatUS $139. INV-000002 cost less, so its Min Ask is lower and it leads.
    listings = [listing("A", "150"), listing("B", "160")]
    units = {"A": linked("INV-000001", cost="110.00"), "B": linked("INV-000002", cost="85.00")}

    result = by_listing(decide_targets(listings, units, market(standard=("139", "140"))))

    assert result["B"].action == "propose" and result["B"].proposed == Decimal("139")
    assert result["A"].reason == "not_leader" and result["A"].detail == "INV-000002 leads"


def test_the_leader_never_goes_below_its_min_ask():
    # Cost $85 Standard has a Min Ask of $103; the competitor is at $100.
    result = decide_targets([listing("A", "150")], {"A": linked("INV-000001")}, market(standard=("99", "100")))

    assert result[0].target == Decimal("99") and result[0].min_ask == Decimal("103")
    assert result[0].proposed == Decimal("103")


def test_standard_undercuts_the_lower_of_lowest_ask_and_beat_us():
    units = {"A": linked("INV-000001", cost="50.00")}
    # lowestAsk $140 - $1 = $139 is below beatUS $139.50.
    assert decide_targets([listing("A", "150")], units, market(standard=("139.50", "140")))[0].proposed == Decimal("139")
    # beatUS $135 is below lowestAsk - $1.
    assert decide_targets([listing("A", "150")], units, market(standard=("135", "140")))[0].proposed == Decimal("135")


def test_flex_uses_beat_us_only_and_rounds_down_to_a_whole_dollar():
    units = {"A": linked("INV-000001", cost="50.00")}
    # Flex lowestAsk is ignored, even when missing.
    result = decide_targets([listing("A", "150", kind="FLEX")], units, market(flex=("138.40", None)))

    assert result[0].action == "propose" and result[0].proposed == Decimal("138")


def test_standard_and_flex_in_the_same_size_are_separate_groups():
    listings = [listing("S", "150"), listing("F", "150", kind="FLEX")]
    units = {"S": linked("INV-000001", cost="50.00"), "F": linked("INV-000002", cost="50.00")}

    result = by_listing(decide_targets(listings, units, market(standard=("139", "140"), flex=("129", None))))

    assert result["S"].proposed == Decimal("139") and result["F"].proposed == Decimal("129")


def test_missing_market_numbers_hold_the_group():
    units = {"A": linked("INV-000001")}
    assert decide_targets([listing("A", "150")], units, market(standard=("139", None)))[0].reason == "missing_market_data"
    assert decide_targets([listing("A", "150")], units, {})[0].detail == "no market data"


def test_listings_that_cant_be_priced_safely_never_lead():
    listings = [
        listing("NOUNIT", "150"),
        listing("BLOCKED", "150"),
        listing("BROKEN", "150", problems=("style code",)),
        listing("OK", "170"),
    ]
    units = {
        "BLOCKED": linked("INV-000001", blocked=True, reason="cost cell blank"),
        "BROKEN": linked("INV-000002", cost="10.00"),
        "OK": linked("INV-000003", cost="110.00"),
    }

    result = by_listing(decide_targets(listings, units, market(standard=("139", "140"))))

    assert result["NOUNIT"].reason == "no_linked_unit"
    assert result["BLOCKED"].reason == "no_floor" and result["BLOCKED"].detail == "blocked: cost cell blank"
    assert result["BROKEN"].reason == "listing_problems"
    assert result["OK"].action == "propose"


def test_leader_ties_go_to_the_earliest_purchase_then_lowest_id():
    listings = [listing("A", "150"), listing("B", "150"), listing("C", "150")]
    units = {
        "A": linked("INV-000003", bought="09/05/2026"),
        "B": linked("INV-000002", bought="09/01/2026"),
        "C": linked("INV-000001", bought="09/05/2026"),
    }

    result = by_listing(decide_targets(listings, units, market(standard=("139", "140"))))

    assert [k for k, d in result.items() if d.action == "propose"] == ["B"]


def proposal(current, beat_us, cost="50.00", lowest=None, bid=None):
    lowest = lowest or str(Decimal(beat_us) + 1)
    decisions = decide_targets([listing("A", current)], {"A": linked("INV-000001", cost=cost)},
                               market(standard=(beat_us, lowest), bid=bid))
    return decisions[0]


def matching_payout(decision):
    return check_listing_payout(decision.current_ask, "STANDARD", None)


def test_a_drop_of_up_to_20_dollars_would_lower():
    decision = proposal("150", "130")
    assert decision.proposed == Decimal("130")

    result = decide_action(decision, matching_payout(decision))

    assert result.action == "would_lower" and not result.flagged


def test_a_drop_over_20_dollars_holds_and_is_flagged():
    result = decide_action(proposal("150", "129"), None)
    assert result.action == "hold" and result.reason == "daily_limit" and result.flagged
    assert result.detail.startswith(
        "can't lower today. Wants $150 -> $129 ($21 drop); the bot already lowered it $0 today, "
        "so $20.00 of the $20.00 daily limit is left. Change it by hand if you agree."
    )
    assert "beatUS $129" in result.detail and "lowestAsk $130" in result.detail


def test_the_daily_limit_counts_the_bots_earlier_drops_today():
    ten = Decimal("10")
    wants_ten = proposal("150", "140")
    wants_eleven = proposal("150", "139")

    assert decide_action(wants_ten, None, ten).reason == "payout_not_checked"
    assert needs_payout_check(wants_ten, ten)
    held = decide_action(wants_eleven, None, ten)
    assert held.reason == "daily_limit" and held.flagged
    assert "the bot already lowered it $10 today, so $10.00 of the $20.00 daily limit is left" in held.detail
    assert not needs_payout_check(wants_eleven, ten)
    # Past the limit already: nothing more today.
    assert decide_action(proposal("150", "145"), None, Decimal("20")).reason == "daily_limit"


def test_a_new_ask_at_or_below_the_highest_bid_holds_and_is_flagged():
    at_bid = decide_action(proposal("150", "140", bid="140"), None)
    assert at_bid.reason == "at_or_below_bid" and at_bid.flagged
    assert at_bid.detail == "$140 is at or below the highest bid $140; it would sell immediately"

    below_bid = decide_action(proposal("150", "140", bid="142.50"), None)
    assert below_bid.reason == "at_or_below_bid"

    # A bid under the new ask can't buy it: the payout check comes next.
    assert decide_action(proposal("150", "140", bid="139"), None).reason == "payout_not_checked"
    # No bids at all: no limit.
    assert decide_action(proposal("150", "140"), None).reason == "payout_not_checked"


def test_standard_lowest_ask_below_mine_is_someone_else_even_when_beat_us_is_close():
    # Example asking price $203, competitor at $202, beatUS $202.
    decision = proposal("203", "202", lowest="202")
    assert decision.action == "propose" and decision.proposed == Decimal("201")

    # lowestAsk at my own ask: it's mine, hold.
    assert proposal("203", "202", lowest="203").reason == "already_lowest"


def test_the_repricer_only_lowers():
    # Competitor at $100, but cost $85 gives a Min Ask of $103: the proposal is the
    # current $103 ask itself, so nothing is lowered.
    decision = proposal("103", "99", cost="85.00")
    assert decision.proposed == Decimal("103")
    assert decide_action(decision, None).reason == "no_lower_price"


def test_an_ask_already_below_its_min_ask_is_flagged_never_raised():
    # Cost $85 Standard: Min Ask $103, current ask $95, competitor at $90.
    below = proposal("95", "89", cost="85.00")
    assert below.action == "propose" and below.proposed == Decimal("103")
    result = decide_action(below, None)
    assert result.reason == "below_floor" and result.flagged and "$95" in result.detail

    already_lowest = decide_targets([listing("A", "95")], {"A": linked("INV-000001")}, market(standard=("94", "95")))[0]
    assert already_lowest.reason == "already_lowest"
    assert decide_action(already_lowest, None).reason == "below_floor"


def test_the_payout_check_must_pass_before_lowering():
    decision = proposal("150", "140")
    assert needs_payout_check(decision)
    assert decide_action(decision, None).reason == "payout_not_checked"

    changed_fees = check_listing_payout(Decimal("150"), "STANDARD", stockx_payout("126.00"))
    result = decide_action(decision, changed_fees)
    assert result.reason == "fee_mismatch" and result.detail.startswith("fees may have changed")


def test_holds_from_the_target_step_pass_through():
    held = decide_targets([listing("A", "150")], {}, market(standard=("139", "140")))[0]
    assert not needs_payout_check(held)
    assert decide_action(held, None).reason == "no_linked_unit"


def test_a_group_with_anything_not_in_cad_holds():
    units = {"A": linked("INV-000001", cost="50.00"), "B": linked("INV-000002", cost="50.00")}
    usd_listing = [listing("A", "150"), replace(listing("B", "160"), currency_code="USD")]
    result = decide_targets(usd_listing, units, market(standard=("139", "140")))
    assert {d.reason for d in result} == {"wrong_currency"}

    usd_market = {k: replace(v, currency_code="USD") for k, v in market(standard=("139", "140")).items()}
    assert decide_targets([listing("A", "150")], units, usd_market)[0].detail == "currencies CAD, USD"


prices = st.one_of(st.none(), st.decimals(min_value=Decimal("0.01"), max_value=Decimal("3000"), places=2))


@st.composite
def repricer_inputs(draw):
    kind = draw(st.sampled_from(["STANDARD", "FLEX"]))
    count = draw(st.integers(min_value=1, max_value=3))
    listings, units = [], {}
    for n in range(count):
        listing_id = f"L{n}"
        ask = draw(st.integers(min_value=1, max_value=3000))
        listings.append(listing(listing_id, str(ask), kind=kind))
        if draw(st.booleans()) or n == 0:
            cost = draw(prices)
            override = draw(st.one_of(st.none(), st.decimals(min_value=Decimal("1"), max_value=Decimal("3000"), places=2)))
            units[listing_id] = linked(
                f"INV-{n:06d}", cost=None if cost is None else str(cost),
                floor_override=None if override is None else str(override),
                blocked=draw(st.booleans()),
            )
    beat_us, lowest = draw(prices), draw(prices)
    data = market(standard=(beat_us, lowest)) if kind == "STANDARD" else market(flex=(beat_us, lowest))
    if draw(st.booleans()):
        data = {}
    return kind, listings, units, data


@given(repricer_inputs())
def test_no_proposed_price_ever_pays_at_or_below_the_floor(inputs):
    kind, listings, units, data = inputs
    asks = {l.listing_id: l.amount for l in listings}

    for decision in decide_targets(listings, units, data):
        result = decide_action(decision, check_listing_payout(decision.current_ask, kind, None))
        if result.action in ("propose", "would_lower"):
            unit_ = units[result.listing_id]
            assert payout_is_safe(payout_for_ask(result.proposed, kind), floor_for(unit_))
            assert result.proposed == result.proposed.to_integral_value()
        if result.action == "would_lower":
            assert result.proposed < asks[result.listing_id]
            assert asks[result.listing_id] - result.proposed <= Decimal("20")
        # Every missing input holds.
        unit_ = units.get(result.listing_id)
        if not data or unit_ is None or floor_for(unit_).amount is None:
            assert result.action == "hold"


def test_other_inventory_types_are_skipped():
    result = decide_targets([listing("D", "150", kind="DIRECT")], {}, market())
    assert result[0].reason == "unsupported_type" and result[0].detail == "DIRECT"


def test_an_unreadable_own_ask_holds_the_whole_size():
    unreadable = replace(listing("B", "160"), amount=None, problems=("amount",))
    decisions = decide_targets(
        [listing("A", "150"), unreadable],
        {"A": linked("INV-000001"), "B": linked("INV-000002")},
        market(standard=("139", "140")),
    )

    assert {d.listing_id: d.reason for d in decisions} == {"A": "own_ask_unknown", "B": "own_ask_unknown"}
    assert decisions[0].detail == "can't read the ask of listing B"


def test_an_unreadable_highest_bid_holds_the_size_but_no_bids_does_not():
    data = market(standard=("139", "140"))
    key = next(iter(data))
    unreadable = {key: replace(data[key], highest_bid_unreadable=True)}

    (held,) = decide_targets([listing("A", "150")], {"A": linked("INV-000001")}, unreadable)
    (moves,) = decide_targets([listing("A", "150")], {"A": linked("INV-000001")}, data)

    assert (held.reason, held.detail) == ("bad_market_data", "StockX's highest bid can't be read")
    assert moves.action == "propose"
