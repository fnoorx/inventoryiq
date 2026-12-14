"""StockX fees, the payout floor and the minimum ask for the repricer.

Payout is what the seller receives for an ask (the buyer's price) after fees:

    payout = ask - max(8% x ask, $7.00) - 3% x ask - shipping

Shipping is $6.00 for Standard (always the full $6, even when a combined
shipment costs less) and $0.00 for Flex. Each fee is rounded to the cent.
Any other inventory type has no payout here, so the repricer holds it.

The floor is the lowest payout the seller accepts: the unit's Floor Override
when set, otherwise its Total Cost. Payout must be strictly above Total Cost,
or at least the override. A blocked unit or one without a usable cost has no
floor, never a $0 floor.

StockX asks are whole dollars, so the minimum ask is the lowest whole-dollar
ask whose payout is safe against the floor.

The fee rates below are settings the seller updates when StockX changes them.
Before changing an ask, the repricer compares the formula with the payout
StockX shows for the listing's current ask (``check_listing_payout``). A gap
over a few cents (currency conversion) means the rates may be out of date:
that listing holds and the gap is reported. No StockX payout means the
formula is used.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP

from services.inventory_repository import InventoryUnit
from services.stockx_selling import ListingPayout


CENT = Decimal("0.01")
# Currency conversion moves StockX's fees by a cent or two; a fee change moves
# them by dollars.
PAYOUT_TOLERANCE = Decimal("0.05")
PAYOUT_CURRENCY = "CAD"
PAYOUT_MATCH = "match"
PAYOUT_MISSING = "no_payout"
PAYOUT_MISMATCH = "mismatch"
PAYOUT_NO_FEE_MODEL = "no_fee_model"
DOLLAR = Decimal("1")
SELLER_FEE_RATE = Decimal("0.08")
SELLER_FEE_MINIMUM = Decimal("7.00")
PROCESSING_FEE_RATE = Decimal("0.03")
SHIPPING_FEE = {"STANDARD": Decimal("6.00"), "FLEX": Decimal("0.00")}


@dataclass(frozen=True)
class Floor:
    amount: Decimal | None
    is_override: bool = False
    hold_reason: str | None = None


@dataclass(frozen=True)
class PayoutCheck:
    status: str
    formula: Decimal | None
    stockx: Decimal | None = None
    note: str | None = None

    @property
    def gap(self) -> Decimal | None:
        if self.formula is None or self.stockx is None:
            return None
        return self.formula - self.stockx

    @property
    def holds(self) -> bool:
        return self.status in (PAYOUT_MISMATCH, PAYOUT_NO_FEE_MODEL)


@dataclass(frozen=True)
class MinAsk:
    ask: Decimal | None
    payout: Decimal | None = None
    floor: Floor | None = None
    hold_reason: str | None = None


def cents(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def seller_fee(ask: Decimal) -> Decimal:
    return max(cents(ask * SELLER_FEE_RATE), SELLER_FEE_MINIMUM)


def processing_fee(ask: Decimal) -> Decimal:
    return cents(ask * PROCESSING_FEE_RATE)


def payout_for_ask(ask: Decimal, inventory_type: str) -> Decimal | None:
    """The payout for this ask, or None for an unknown type or an unusable ask."""
    shipping = SHIPPING_FEE.get((inventory_type or "").strip().upper())
    if shipping is None or not isinstance(ask, Decimal) or not ask.is_finite() or ask <= 0:
        return None
    return ask - seller_fee(ask) - processing_fee(ask) - shipping


def fee_settings_text(inventory_type: str) -> str | None:
    """The fee settings a payout was worked out with, for the decision log."""
    shipping = SHIPPING_FEE.get((inventory_type or "").strip().upper())
    if shipping is None:
        return None
    return (
        f"seller {percent(SELLER_FEE_RATE)}% min ${SELLER_FEE_MINIMUM}, "
        f"processing {percent(PROCESSING_FEE_RATE)}%, shipping ${shipping}"
    )


def percent(rate: Decimal) -> str:
    return format((rate * 100).normalize(), "f")


def check_listing_payout(ask: Decimal, inventory_type: str, stockx: ListingPayout | None) -> PayoutCheck:
    """Compare the formula with StockX's payout for the listing's current ask."""
    formula = payout_for_ask(ask, inventory_type)
    if formula is None:
        return PayoutCheck(PAYOUT_NO_FEE_MODEL, None, note=f"no fee model for {inventory_type!r} or ask {ask!r}")
    if stockx is None or stockx.total_payout is None:
        return PayoutCheck(PAYOUT_MISSING, formula, note="StockX gave no payout; using the formula")
    if (stockx.currency_code or "").strip().upper() != PAYOUT_CURRENCY:
        return PayoutCheck(
            PAYOUT_MISSING, formula,
            note=f"StockX payout is in {stockx.currency_code or 'no currency'}; using the formula",
        )
    if abs(formula - stockx.total_payout) > PAYOUT_TOLERANCE:
        return PayoutCheck(
            PAYOUT_MISMATCH, formula, stockx.total_payout,
            note=f"fees may have changed: StockX ${stockx.total_payout} vs formula ${formula} at ${ask}",
        )
    return PayoutCheck(PAYOUT_MATCH, formula, stockx.total_payout)


def floor_for(unit: InventoryUnit) -> Floor:
    if unit.repricer_blocked:
        return Floor(None, hold_reason=f"blocked: {unit.repricer_block_reason or 'no reason given'}")
    if unit.floor_override is not None:
        if unit.floor_override <= 0:
            return Floor(None, hold_reason="floor_override is not above $0")
        return Floor(unit.floor_override, is_override=True)
    if unit.total_cost is None or unit.total_cost <= 0:
        return Floor(None, hold_reason="no usable Total Cost")
    return Floor(unit.total_cost)


def payout_is_safe(payout: Decimal | None, floor: Floor) -> bool:
    if payout is None or floor.amount is None:
        return False
    return payout >= floor.amount if floor.is_override else payout > floor.amount


def min_ask(unit: InventoryUnit, inventory_type: str) -> MinAsk:
    """The lowest whole-dollar ask whose payout is safe, or a hold reason."""
    floor = floor_for(unit)
    if floor.amount is None:
        return MinAsk(None, floor=floor, hold_reason=floor.hold_reason)
    if payout_for_ask(DOLLAR, inventory_type) is None:
        return MinAsk(None, floor=floor, hold_reason=f"no fee model for inventory type {inventory_type!r}")

    # Payout rises with the ask, so start near the answer and step to it.
    shipping = SHIPPING_FEE[inventory_type.strip().upper()]
    rate = DOLLAR - SELLER_FEE_RATE - PROCESSING_FEE_RATE
    ask = max(DOLLAR, ((floor.amount + shipping) / rate).to_integral_value(rounding=ROUND_CEILING))
    while not payout_is_safe(payout_for_ask(ask, inventory_type), floor):
        ask += DOLLAR
    while ask > DOLLAR and payout_is_safe(payout_for_ask(ask - DOLLAR, inventory_type), floor):
        ask -= DOLLAR
    return MinAsk(ask, payout=payout_for_ask(ask, inventory_type), floor=floor)
