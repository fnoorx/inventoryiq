"""The repricer's target price for each of the seller's StockX listings.

Pure decision logic: it reads nothing and writes nothing. The caller passes the
active listings, the unit linked to each one and the market data per variant.

Listings are grouped by product, variant (size) and inventory type. A group
with any listing or market data not in CAD holds (costs and fees are CAD).
Within a group:

1. The market numbers the type needs must be present: Standard needs
   ``lowestAsk`` and ``beatUS``, Flex needs ``beatUS``. A highest bid StockX
   sent but that can't be read, or an own active listing whose ask can't be
   read (it might be the lowest), also holds every listing in the group.
2. Is the lowest ask the seller's own? StockX's numbers include the seller's
   asks. Standard: yes when ``lowestAsk`` is at or above the seller's lowest
   ask in the group (a lower ``lowestAsk`` is someone else's, whatever
   ``beatUS`` says). Flex (``lowestAsk`` is ignored): yes when ``beatUS`` is
   within $1 of the seller's lowest ask. If so, every listing holds.
3. Target: Standard = min(``lowestAsk`` - $1, ``beatUS``); Flex = ``beatUS``.
   Rounded down to a whole dollar (asks are whole dollars).
4. One leader moves: the listing whose unit has the lowest Min Ask (ties:
   earliest purchase, then inventory ID). Its proposed price is the higher of
   the target and its Min Ask. Every other listing holds, so the seller's
   pairs never undercut each other.

``decide_action`` then decides whether to act (shadow mode: would_lower or
hold; nothing is sent):

- a current ask below its Min Ask holds and is flagged (the bot never raises);
- the repricer only lowers (``no_lower_price``);
- a new ask at or below the highest bid holds and is flagged: it would sell
  immediately (``at_or_below_bid``); no bids means no limit;
- the bot lowers a listing by at most $20 per Toronto calendar day in total
  (only its own drops count); a drop past that holds and is flagged with what
  it wanted, for the seller to do by hand (``daily_limit``);
- the payout check must pass (``fee_mismatch`` when the fees may have changed).

Re-checking that the listing is still active and has no pending change right
before sending a price belongs to the live phase.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, ROUND_FLOOR

from services.inventory_repository import InventoryUnit
from services.inventory_service import parse_sheet_date
from services.repricer_fees import MinAsk, PayoutCheck, min_ask
from services.stockx_selling import ACTIVE_STATUS, CURRENCY_CODE, Listing, MarketBlock, VariantMarketData


DOLLAR = Decimal("1")
# beatUS this close below the seller's lowest ask is StockX beating the seller.
SELF_UNDERCUT_MARGIN = Decimal("1")

# The most the bot lowers one listing per America/Toronto calendar day, counting
# only its own drops. A drop past it is held and flagged for manual repricing.
DAILY_DROP_LIMIT = Decimal("20.00")

PROPOSE = "propose"
HOLD = "hold"
WOULD_LOWER = "would_lower"

ALREADY_LOWEST = "already_lowest"
NOT_LEADER = "not_leader"
MISSING_MARKET_DATA = "missing_market_data"
BAD_MARKET_DATA = "bad_market_data"
UNSUPPORTED_TYPE = "unsupported_type"
NOT_ACTIVE = "not_active"
LISTING_PROBLEMS = "listing_problems"
NO_LINKED_UNIT = "no_linked_unit"
NO_FLOOR = "no_floor"
WRONG_CURRENCY = "wrong_currency"
BELOW_FLOOR = "below_floor"
NO_LOWER_PRICE = "no_lower_price"
DAILY_LIMIT = "daily_limit"
AT_OR_BELOW_BID = "at_or_below_bid"
FEE_MISMATCH = "fee_mismatch"
PAYOUT_NOT_CHECKED = "payout_not_checked"
OWN_ASK_UNKNOWN = "own_ask_unknown"


@dataclass(frozen=True)
class TargetDecision:
    listing_id: str
    inventory_id: str | None
    action: str
    reason: str | None = None
    detail: str | None = None
    current_ask: Decimal | None = None
    target: Decimal | None = None
    proposed: Decimal | None = None
    min_ask: Decimal | None = None
    beat_us: Decimal | None = None
    lowest_ask: Decimal | None = None
    my_lowest_ask: Decimal | None = None
    highest_bid: Decimal | None = None
    # Needs the seller's attention in update-inventory (below_floor, at_or_below_bid, daily_limit).
    flagged: bool = False


def decide_targets(
    listings: list[Listing],
    units_by_listing: dict[str, InventoryUnit],
    market: dict[tuple[str, str], VariantMarketData],
) -> list[TargetDecision]:
    groups: dict[tuple[str, str, str], list[Listing]] = {}
    decisions: list[TargetDecision] = []
    for listing in listings:
        unit = units_by_listing.get(listing.listing_id)
        if listing.inventory_type not in ("STANDARD", "FLEX"):
            decisions.append(hold(listing, unit, UNSUPPORTED_TYPE, listing.inventory_type or "blank"))
        else:
            groups.setdefault((listing.product_id, listing.variant_id, listing.inventory_type), []).append(listing)

    for (product_id, variant_id, inventory_type), group in groups.items():
        data = market.get((product_id, variant_id))
        # Costs and fees are CAD; anything else can't be compared, so the group holds.
        currencies = {l.currency_code for l in group} | ({data.currency_code} if data else set())
        if currencies - {CURRENCY_CODE}:
            detail = "currencies " + ", ".join(sorted(c or "blank" for c in currencies))
            decisions += [hold(l, units_by_listing.get(l.listing_id), WRONG_CURRENCY, detail) for l in group]
            continue
        block = None if data is None else data.block_for(inventory_type)
        decisions += decide_group(
            group, units_by_listing, inventory_type, block,
            None if data is None else data.highest_bid,
            bid_unreadable=data is not None and data.highest_bid_unreadable,
        )
    return decisions


def decide_group(
    group: list[Listing],
    units_by_listing: dict[str, InventoryUnit],
    inventory_type: str,
    block: MarketBlock | None,
    highest_bid: Decimal | None = None,
    bid_unreadable: bool = False,
) -> list[TargetDecision]:
    def unit(listing: Listing) -> InventoryUnit | None:
        return units_by_listing.get(listing.listing_id)

    floor_asks = {
        l.listing_id: min_ask(units_by_listing[l.listing_id], inventory_type)
        for l in group
        if l.listing_id in units_by_listing
    }

    def held(listing: Listing, reason: str, detail: str | None = None, **values) -> TargetDecision:
        floor_ask = floor_asks.get(listing.listing_id)
        return hold(listing, unit(listing), reason, detail, min_ask=floor_ask and floor_ask.ask, **values)

    beat_us = None if block is None else block.beat_us
    lowest_ask = None if block is None else block.lowest_ask
    asks = [l.amount for l in group if l.status == ACTIVE_STATUS and l.amount is not None]
    my_lowest = min(asks, default=None)
    market = {"beat_us": beat_us, "lowest_ask": lowest_ask, "my_lowest_ask": my_lowest, "highest_bid": highest_bid}

    needed = {"beatUS": beat_us} if inventory_type == "FLEX" else {"lowestAsk": lowest_ask, "beatUS": beat_us}
    missing = [name for name, value in needed.items() if value is None]
    if missing or my_lowest is None:
        if block is None:
            detail = "no market data"
        else:
            detail = ("missing " + ", ".join(missing)) if missing else "no active ask"
        return [held(l, MISSING_MARKET_DATA, detail, **market) for l in group]
    if bid_unreadable:
        return [held(l, BAD_MARKET_DATA, "StockX's highest bid can't be read", **market) for l in group]
    unknown = [l.listing_id for l in group if l.status == ACTIVE_STATUS and l.amount is None]
    if unknown:
        # The unreadable ask might be the lowest: no one in the group may move.
        detail = "can't read the ask of listing " + ", ".join(unknown)
        return [held(l, OWN_ASK_UNKNOWN, detail, **market) for l in group]

    if inventory_type == "STANDARD":
        mine_is_lowest = lowest_ask >= my_lowest
    else:
        mine_is_lowest = beat_us >= my_lowest - SELF_UNDERCUT_MARGIN
    if mine_is_lowest:
        return [held(l, ALREADY_LOWEST, **market) for l in group]

    raw_target = beat_us if inventory_type == "FLEX" else min(lowest_ask - DOLLAR, beat_us)
    target = raw_target.to_integral_value(rounding=ROUND_FLOOR)
    if target < DOLLAR:
        return [held(l, BAD_MARKET_DATA, f"target ${raw_target}", **market) for l in group]

    decisions: list[TargetDecision] = []
    candidates: list[tuple[Listing, InventoryUnit, MinAsk]] = []
    for listing in group:
        linked = unit(listing)
        if listing.status != ACTIVE_STATUS:
            decisions.append(held(listing, NOT_ACTIVE, listing.status, target=target, **market))
        elif listing.problems or listing.amount is None:
            detail = ", ".join(listing.problems) or "no ask amount"
            decisions.append(held(listing, LISTING_PROBLEMS, detail, target=target, **market))
        elif linked is None:
            decisions.append(held(listing, NO_LINKED_UNIT, target=target, **market))
        else:
            floor_ask = floor_asks[listing.listing_id]
            if floor_ask.ask is None:
                decisions.append(held(listing, NO_FLOOR, floor_ask.hold_reason, target=target, **market))
            else:
                candidates.append((listing, linked, floor_ask))

    if not candidates:
        return decisions
    leader = min(candidates, key=lambda c: (c[2].ask, purchase_day(c[1]), c[1].inventory_id))
    for listing, linked, floor_ask in candidates:
        if listing is leader[0]:
            decisions.append(
                TargetDecision(
                    listing.listing_id, linked.inventory_id, PROPOSE,
                    current_ask=listing.amount, target=target, proposed=max(target, floor_ask.ask),
                    min_ask=floor_ask.ask, **market,
                )
            )
        else:
            decisions.append(
                held(listing, NOT_LEADER, f"{leader[1].inventory_id} leads", target=target, **market)
            )
    return decisions


def needs_payout_check(decision: TargetDecision, dropped_today: Decimal = Decimal("0")) -> bool:
    """True when only the payout check stands between this proposal and a lower ask."""
    return decide_action(decision, None, dropped_today).reason == PAYOUT_NOT_CHECKED


def decide_action(
    decision: TargetDecision, payout: PayoutCheck | None, dropped_today: Decimal = Decimal("0")
) -> TargetDecision:
    """Turn a target decision into would_lower or hold (shadow mode: nothing is sent).

    ``payout`` is the check of the formula against StockX's payout for this
    listing's current ask; the caller reads it only when ``needs_payout_check``.
    ``dropped_today`` is how much the bot itself already lowered this listing
    today (Toronto). Shadow mode never lowers anything, so it is $0 there; the
    live phase reads it from its record of sent price changes.
    """
    current, floor_ask = decision.current_ask, decision.min_ask
    if current is not None and floor_ask is not None and current < floor_ask:
        return replace(
            decision, action=HOLD, reason=BELOW_FLOOR, flagged=True,
            detail=f"ask ${current} is below the minimum ask ${floor_ask}; the bot never raises it",
        )
    if decision.action != PROPOSE:
        return decision
    if decision.proposed >= current:
        return replace(decision, action=HOLD, reason=NO_LOWER_PRICE)
    bid = decision.highest_bid
    if bid is not None and decision.proposed <= bid:
        return replace(
            decision, action=HOLD, reason=AT_OR_BELOW_BID, flagged=True,
            detail=f"${decision.proposed} is at or below the highest bid ${bid}; it would sell immediately",
        )
    drop = current - decision.proposed
    left = max(DAILY_DROP_LIMIT - dropped_today, Decimal("0"))
    if drop > left:
        return replace(
            decision, action=HOLD, reason=DAILY_LIMIT, flagged=True,
            detail=(
                f"can't lower today. Wants ${current} -> ${decision.proposed} (${drop} drop); "
                f"the bot already lowered it ${dropped_today} today, so ${left} of the "
                f"${DAILY_DROP_LIMIT} daily limit is left. Change it by hand if you agree. "
                f"beatUS {money_text(decision.beat_us)}, lowestAsk {money_text(decision.lowest_ask)}, "
                f"minimum ask ${floor_ask}"
            ),
        )
    if payout is None:
        return replace(decision, action=HOLD, reason=PAYOUT_NOT_CHECKED)
    if payout.holds:
        return replace(decision, action=HOLD, reason=FEE_MISMATCH, detail=payout.note)
    return replace(decision, action=WOULD_LOWER, detail=payout.note)


def money_text(value: Decimal | None) -> str:
    return "missing" if value is None else f"${value}"


def hold(listing: Listing, unit: InventoryUnit | None, reason: str, detail: str | None, **values) -> TargetDecision:
    return TargetDecision(
        listing.listing_id,
        None if unit is None else unit.inventory_id,
        HOLD,
        reason=reason,
        detail=detail,
        current_ask=listing.amount,
        **values,
    )


def purchase_day(unit: InventoryUnit) -> date:
    return parse_sheet_date(unit.purchase_date) or date.max
