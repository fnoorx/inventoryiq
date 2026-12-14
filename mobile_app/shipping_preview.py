"""Pure shipment/tracking preview against copied, ID-keyed records.

This never buys a label, calls a carrier, mutates a database, or infers delivery.
The caller must repeat every exact-ID and old-value check at any later write.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence
import re


INVENTORY_ID = re.compile(r"INV-(?:[0-9]{6}|[1-9][0-9]{6,})\Z")
HEX_ID = re.compile(r"[0-9a-f]{32}\Z")
TRACKING = re.compile(r"[A-Za-z0-9-]{4,80}\Z")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .&/()-]{0,59}\Z")
STATES = frozenset({"ready", "labelled", "handed_to_carrier", "delivered", "failed", "needs_review"})
ACTIVE_SHIPMENT_STATES = frozenset({"ready", "labelled", "handed_to_carrier", "delivered", "needs_review"})


@dataclass(frozen=True)
class ShippingRequest:
    inventory_id: str
    sale_id: str
    carton_id: str
    state: str
    carrier: str | None = None
    service: str | None = None
    tracking: str | None = None


@dataclass(frozen=True)
class UnitSnapshot:
    inventory_id: str
    status: str
    identity_hold: str | None = None


@dataclass(frozen=True)
class SaleLink:
    sale_id: str
    inventory_id: str
    state: str


@dataclass(frozen=True)
class CartonSnapshot:
    carton_id: str
    state: str


@dataclass(frozen=True)
class PackingLink:
    carton_id: str
    inventory_id: str
    state: str


@dataclass(frozen=True)
class ShipmentClaim:
    shipment_id: str
    sale_id: str
    carton_id: str
    inventory_id: str
    state: str


@dataclass(frozen=True)
class ShippingPreview:
    inventory_id: str
    sale_id: str
    carton_id: str
    state: str
    carrier: str | None
    service: str | None
    tracking: str | None
    holds: tuple[str, ...]
    ready_for_recording: bool


def _id(value, pattern, message):
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ValueError(message)
    if pattern is INVENTORY_ID and int(value[4:]) < 1:
        raise ValueError(message)
    return value


def _optional(value, pattern, message):
    if value is None:
        return None
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ValueError(message)
    return value


def _rows(grouped, key, expected_type):
    if not isinstance(grouped, Mapping) or key not in grouped:
        return None
    rows = grouped[key]
    if not isinstance(rows, (tuple, list)) or len(rows) > 100 or any(
        not isinstance(row, expected_type) for row in rows
    ):
        raise ValueError("Provide bounded copied records grouped by exact ID.")
    return rows


def preview_shipping(
    request: ShippingRequest, *,
    units_by_id: Mapping[str, Sequence[UnitSnapshot]],
    sales_by_id: Mapping[str, Sequence[SaleLink]],
    cartons_by_id: Mapping[str, Sequence[CartonSnapshot]],
    packing_by_unit: Mapping[str, Sequence[PackingLink]],
    shipments_by_unit: Mapping[str, Sequence[ShipmentClaim]],
) -> ShippingPreview:
    """Report holds from a complete copied snapshot, never reserve a shipment."""
    if not isinstance(request, ShippingRequest):
        raise ValueError("Supply one shipment request without buyer details.")
    inventory_id = _id(request.inventory_id, INVENTORY_ID, "Use an exact permanent inventory ID.")
    sale_id = _id(request.sale_id, HEX_ID, "Use an exact sale ID.")
    carton_id = _id(request.carton_id, HEX_ID, "Use an exact carton ID.")
    if not isinstance(request.state, str) or request.state not in STATES:
        raise ValueError("Choose an explicit shipment state.")
    carrier = _optional(request.carrier, LABEL, "Use a carrier name without buyer details.")
    service = _optional(request.service, LABEL, "Use a service name without buyer details.")
    tracking = _optional(request.tracking, TRACKING, "Use a tracking reference without buyer details.")
    holds = []
    unit_rows = _rows(units_by_id, inventory_id, UnitSnapshot)
    sale_rows = _rows(sales_by_id, sale_id, SaleLink)
    carton_rows = _rows(cartons_by_id, carton_id, CartonSnapshot)
    pack_rows = _rows(packing_by_unit, inventory_id, PackingLink)
    shipment_rows = _rows(shipments_by_unit, inventory_id, ShipmentClaim)
    for rows, issue in (
        (unit_rows, "unit_snapshot_missing"), (sale_rows, "sale_snapshot_missing"),
        (carton_rows, "carton_snapshot_missing"), (pack_rows, "packing_snapshot_missing"),
        (shipment_rows, "shipment_snapshot_missing"),
    ):
        if rows is None:
            holds.append(issue)
    if unit_rows is not None:
        if len(unit_rows) != 1 or unit_rows[0].inventory_id != inventory_id:
            holds.append("unit_identity_ambiguous")
        else:
            unit = unit_rows[0]
            if not isinstance(unit.status, str) or unit.status.strip().casefold() != "sold":
                holds.append("unit_not_sold")
            if unit.identity_hold:
                holds.append("unit_identity_hold")
    if sale_rows is not None:
        matching = [row for row in sale_rows if row.inventory_id == inventory_id]
        if (len(matching) != 1 or any(row.sale_id != sale_id for row in sale_rows)
                or any(row.state not in {"sold", "cancelled", "refunded"} for row in sale_rows)):
            holds.append("sale_link_ambiguous")
        elif matching[0].state != "sold":
            holds.append("sale_not_active")
    if carton_rows is not None:
        if len(carton_rows) != 1 or carton_rows[0].carton_id != carton_id:
            holds.append("carton_identity_ambiguous")
        elif carton_rows[0].state != "sealed":
            holds.append("carton_not_sealed")
    if pack_rows is not None:
        packed = [row for row in pack_rows if row.state == "packed"]
        if (len(packed) != 1 or packed[0].carton_id != carton_id
                or packed[0].inventory_id != inventory_id
                or any(row.inventory_id != inventory_id or row.state not in {"packed", "removed"} for row in pack_rows)):
            holds.append("packing_link_ambiguous")
    if shipment_rows is not None:
        if any(row.inventory_id != inventory_id
               or not isinstance(row.shipment_id, str) or HEX_ID.fullmatch(row.shipment_id) is None
               or not isinstance(row.sale_id, str) or HEX_ID.fullmatch(row.sale_id) is None
               or not isinstance(row.carton_id, str) or HEX_ID.fullmatch(row.carton_id) is None
               or not isinstance(row.state, str) or row.state not in STATES
               for row in shipment_rows):
            holds.append("shipment_link_ambiguous")
        if any(row.state in ACTIVE_SHIPMENT_STATES for row in shipment_rows):
            holds.append("active_shipment_exists")
        if any(row.sale_id != sale_id or row.carton_id != carton_id for row in shipment_rows):
            holds.append("shipment_link_ambiguous")
    if tracking is not None and carrier is None:
        holds.append("carrier_missing_for_tracking")
    if request.state == "handed_to_carrier" and carrier is None:
        holds.append("carrier_missing_for_handoff")
    if request.state == "delivered":
        holds.append("delivery_unverified")
    if request.state in {"failed", "needs_review"}:
        holds.append("shipment_needs_review")
    return ShippingPreview(
        inventory_id, sale_id, carton_id, request.state, carrier, service, tracking,
        tuple(dict.fromkeys(holds)), not holds,
    )
