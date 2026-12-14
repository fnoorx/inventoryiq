"""Pure, read-only preview of one direct/private sale against copied snapshots.

No provider, database or Sheet is imported here. A preview is not a sale claim:
the same permanent inventory ID and old values must be checked again when a
separately reviewed test write path is built.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Mapping, Sequence
import re
from uuid import UUID

MONEY = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]{1,2})?\Z")
SIGNED_MONEY = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]{1,2})?\Z")
LINK_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
INVENTORY_ID = re.compile(r"INV-(?:[0-9]{6}|[1-9][0-9]{6,})\Z")
MAX_LISTING_VERIFICATION_AGE_SECONDS = 60


def _inventory_id(value):
    if (not isinstance(value, str) or len(value) > 100 or not INVENTORY_ID.fullmatch(value)
            or int(value[4:]) <= 0):
        raise ValueError("Use an exact permanent inventory ID.")
    return value


@dataclass(frozen=True)
class UnitSnapshot:
    inventory_id: str
    status: str
    total_cost: Decimal | str | None
    identity_hold: str | None = None
    stockx_listing_id: str | None = None


@dataclass(frozen=True)
class CartonClaim:
    inventory_id: str
    carton_id: str
    state: str
    ready_for_shipment: bool = False


@dataclass(frozen=True)
class SaleClaim:
    inventory_id: str
    sale_id: str
    state: str  # open, sold or cancelled.


@dataclass(frozen=True)
class ListingSnapshot:
    inventory_id: str
    listing_id: str
    state: str  # active, inactive or unknown.
    verification: InactiveListingVerification | None = None


@dataclass(frozen=True)
class InactiveListingVerification:
    """Evidence from an injected authenticated StockX GET, never a UI toggle."""

    inventory_id: str
    listing_id: str
    observed_status: str
    observed_at: str
    source: str
    read_id: str


@dataclass(frozen=True)
class DirectSaleRequest:
    inventory_id: str
    sold_at: str
    item_price: Decimal | str | None
    net_received: Decimal | str | None = None
    platform_fee: Decimal | str | None = None
    processing_fee: Decimal | str | None = None
    shipping_charged: Decimal | str | None = None
    postage_paid: Decimal | str | None = None
    sales_tax: Decimal | str | None = None
    currency: str = "CAD"


@dataclass(frozen=True)
class DirectSalePreview:
    inventory_id: str
    channel: str
    currency: str
    sold_at: str | None
    item_price: str | None
    total_cost: str | None
    net_received: str | None
    platform_fee: str | None
    processing_fee: str | None
    shipping_charged: str | None
    postage_paid: str | None
    sales_tax: str | None
    profit: str | None
    holds: tuple[str, ...]
    ready_for_confirmation: bool


def _amount(value, *, positive=False, signed=False):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (Decimal, str)):
        raise ValueError("Enter exact CAD amounts as Decimal or decimal text; never float.")
    raw = str(value)
    if not (SIGNED_MONEY if signed else MONEY).fullmatch(raw):
        raise ValueError("Enter an exact CAD amount with at most two decimal places.")
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        raise ValueError("Enter a valid CAD amount.") from None
    if not amount.is_finite() or (positive and amount <= 0):
        raise ValueError("Enter a positive CAD amount.")
    rounded = amount.quantize(Decimal("0.01"))
    return format(Decimal("0.00") if rounded == 0 else rounded, ".2f")


def _date(value):
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("Enter a sale timestamp with an explicit time zone.")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("Enter a sale timestamp with an explicit time zone.") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Enter a sale timestamp with an explicit time zone.")
    return parsed.isoformat()


def _records(snapshots, inventory_id, expected_type):
    if not isinstance(snapshots, Mapping) or inventory_id not in snapshots:
        return None
    values = snapshots[inventory_id]
    if not isinstance(values, (tuple, list)) or any(not isinstance(row, expected_type) for row in values):
        raise ValueError("Provide copied records grouped by permanent inventory ID.")
    return values


def _link(value):
    return isinstance(value, str) and LINK_ID.fullmatch(value) is not None


def _verification_issue(value, *, inventory_id, listing_id, now, max_age_seconds):
    if value is None:
        return "listing_verification_missing"
    if not isinstance(value, InactiveListingVerification):
        return "listing_verification_invalid"
    if (value.inventory_id != inventory_id or value.listing_id != listing_id
            or value.observed_status != "INACTIVE"
            or value.source != "stockx_authenticated_get"):
        return "listing_verification_invalid"
    try:
        parsed_id = UUID(value.read_id)
        observed = datetime.fromisoformat(value.observed_at)
    except (AttributeError, TypeError, ValueError):
        return "listing_verification_invalid"
    if (not isinstance(value.read_id, str) or parsed_id.version != 4
            or parsed_id.hex != value.read_id or observed.tzinfo is None
            or observed.utcoffset() is None or observed > now):
        return "listing_verification_invalid"
    if (now - observed).total_seconds() > max_age_seconds:
        return "listing_verification_stale"
    return None


def preview_direct_sale(
    request: DirectSaleRequest, *,
    units_by_id: Mapping[str, Sequence[UnitSnapshot]],
    cartons_by_id: Mapping[str, Sequence[CartonClaim]],
    sales_by_id: Mapping[str, Sequence[SaleClaim]],
    listings_by_id: Mapping[str, Sequence[ListingSnapshot]],
    now: datetime,
) -> DirectSalePreview:
    """Report holds; final sale confirmation must repeat the StockX GET."""
    if not isinstance(request, DirectSaleRequest):
        raise ValueError("Supply one direct-sale request without buyer details.")
    inventory_id = _inventory_id(request.inventory_id)
    if request.currency != "CAD":
        raise ValueError("Direct sale preview currently accepts CAD only.")
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Supply an aware preview time.")
    sold_at = _date(request.sold_at)
    item_price = _amount(request.item_price, positive=True) if request.item_price is not None else None
    net_received = _amount(request.net_received, signed=True)
    amounts = {name: _amount(getattr(request, name)) for name in (
        "platform_fee", "processing_fee", "shipping_charged", "postage_paid", "sales_tax")}
    holds = []
    if item_price is None:
        holds.append("item_price_missing")

    unit_rows = _records(units_by_id, inventory_id, UnitSnapshot)
    carton_rows = _records(cartons_by_id, inventory_id, CartonClaim)
    sale_rows = _records(sales_by_id, inventory_id, SaleClaim)
    listing_rows = _records(listings_by_id, inventory_id, ListingSnapshot)
    for rows, missing in ((unit_rows, "unit_snapshot_missing"),
                          (carton_rows, "carton_snapshot_missing"),
                          (sale_rows, "sale_snapshot_missing"),
                          (listing_rows, "listing_snapshot_missing")):
        if rows is None:
            holds.append(missing)
    total_cost = None
    unit = None
    if unit_rows is not None:
        if len(unit_rows) != 1 or unit_rows[0].inventory_id != inventory_id:
            holds.append("unit_identity_ambiguous")
        else:
            unit = unit_rows[0]
            total_cost = _amount(unit.total_cost, positive=True) if unit.total_cost is not None else None
            if total_cost is None:
                holds.append("cost_missing")
            if not isinstance(unit.status, str) or unit.status.strip().casefold() != "inventory":
                holds.append("unit_not_available")
            if unit.identity_hold:
                holds.append("unit_identity_hold")
            if unit.stockx_listing_id and not _link(unit.stockx_listing_id):
                holds.append("listing_identity_ambiguous")
    if carton_rows is not None:
        for claim in carton_rows:
            if (claim.inventory_id != inventory_id or not _link(claim.carton_id)
                    or claim.state not in {"packed", "removed"}):
                holds.append("carton_identity_ambiguous")
                break
        active_cartons = [claim for claim in carton_rows if claim.state == "packed"]
        if active_cartons and (len(active_cartons) != 1 or not active_cartons[0].ready_for_shipment):
            holds.append("unit_in_carton")
    if sale_rows is not None:
        for claim in sale_rows:
            if (claim.inventory_id != inventory_id or not _link(claim.sale_id)
                    or claim.state not in {"open", "sold", "cancelled"}):
                holds.append("sale_identity_ambiguous")
                break
        if any(claim.state in {"open", "sold"} for claim in sale_rows):
            holds.append("unit_in_sale")
    if listing_rows is not None:
        for listing in listing_rows:
            if (listing.inventory_id != inventory_id or not _link(listing.listing_id)
                    or listing.state not in {"active", "inactive", "unknown"}):
                holds.append("listing_identity_ambiguous")
                break
        if any(listing.state == "active" for listing in listing_rows):
            holds.append("active_stockx_listing")
        if any(listing.state == "unknown" for listing in listing_rows):
            holds.append("listing_state_unknown")
        if listing_rows and (unit is None or not unit.stockx_listing_id):
            holds.append("listing_identity_ambiguous")
        if unit is not None and unit.stockx_listing_id:
            if len(listing_rows) != 1 or listing_rows[0].listing_id != unit.stockx_listing_id:
                holds.append("listing_identity_ambiguous")
            elif listing_rows[0].state == "inactive":
                issue = _verification_issue(listing_rows[0].verification,
                    inventory_id=inventory_id, listing_id=unit.stockx_listing_id,
                    now=now, max_age_seconds=MAX_LISTING_VERIFICATION_AGE_SECONDS)
                if issue:
                    holds.append(issue)
    profit = (format(Decimal(net_received) - Decimal(total_cost), ".2f")
              if net_received is not None and total_cost is not None else None)
    return DirectSalePreview(
        inventory_id=inventory_id, channel="direct", currency="CAD", sold_at=sold_at,
        item_price=item_price, total_cost=total_cost, net_received=net_received, profit=profit,
        holds=tuple(dict.fromkeys(holds)), ready_for_confirmation=not holds,
        **amounts,
    )
