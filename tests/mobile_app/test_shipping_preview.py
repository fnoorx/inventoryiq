from dataclasses import asdict

import pytest

from mobile_app.shipping_preview import (
    CartonSnapshot, PackingLink, SaleLink, ShipmentClaim, ShippingRequest,
    UnitSnapshot, preview_shipping,
)


UNIT = "INV-000001"
OTHER_UNIT = "INV-000002"
SALE = "11111111111141118111111111111111"
OTHER_SALE = "22222222222242228222222222222222"
CARTON = "aaaaaaaaaaaa4aaa8aaaaaaaaaaaaaaa"
OTHER_CARTON = "bbbbbbbbbbbb4bbb8bbbbbbbbbbbbbbb"
SHIPMENT = "cccccccccccc4ccc8ccccccccccccccc"


def copied(**changes):
    records = {
        "units_by_id": {UNIT: [UnitSnapshot(UNIT, "Sold")]},
        "sales_by_id": {SALE: [SaleLink(SALE, UNIT, "sold")]},
        "cartons_by_id": {CARTON: [CartonSnapshot(CARTON, "sealed")]},
        "packing_by_unit": {UNIT: [PackingLink(CARTON, UNIT, "packed")]},
        "shipments_by_unit": {UNIT: []},
    }
    records.update(changes)
    return records


def request(**changes):
    fields = dict(inventory_id=UNIT, sale_id=SALE, carton_id=CARTON, state="ready")
    fields.update(changes)
    return ShippingRequest(**fields)


def preview(input=None, **changes):
    return preview_shipping(input or request(), **copied(**changes))


def test_clean_ready_preview_keeps_optional_details_null_and_is_read_only():
    records = copied()
    before = repr(records)
    result = preview_shipping(request(), **records)
    assert result.holds == () and result.ready_for_recording is True
    assert result.carrier is None and result.service is None and result.tracking is None
    assert repr(records) == before
    assert all("buyer" not in key and "address" not in key and "label" not in key
               for key in asdict(result))


def test_explicit_handoff_with_tracking_does_not_infer_delivery():
    result = preview(request(state="handed_to_carrier", carrier="Carrier A",
                             service="Expedited Parcel", tracking="CX123456789CA"))
    assert result.ready_for_recording is True
    assert result.state == "handed_to_carrier"
    assert "delivered" not in asdict(result)
    assert preview(request(state="delivered", carrier="Carrier A",
                           tracking="CX123456789CA")).holds == ("delivery_unverified",)


def test_sale_carton_and_unit_links_must_match_exact_ids_and_states():
    wrong_sale = preview(sales_by_id={SALE: [SaleLink(SALE, OTHER_UNIT, "sold")]})
    assert "sale_link_ambiguous" in wrong_sale.holds
    wrong_pack = preview(packing_by_unit={UNIT: [PackingLink(OTHER_CARTON, UNIT, "packed")]})
    assert "packing_link_ambiguous" in wrong_pack.holds
    duplicate_pack = preview(packing_by_unit={UNIT: [PackingLink(CARTON, UNIT, "packed"),
                                                    PackingLink(OTHER_CARTON, UNIT, "packed")]})
    assert "packing_link_ambiguous" in duplicate_pack.holds
    assert "unit_not_sold" in preview(units_by_id={UNIT: [UnitSnapshot(UNIT, "Inventory")]}).holds
    assert "sale_not_active" in preview(sales_by_id={SALE: [SaleLink(SALE, UNIT, "cancelled")]}).holds
    assert "carton_not_sealed" in preview(cartons_by_id={CARTON: [CartonSnapshot(CARTON, "open")]}).holds


def test_missing_and_duplicate_copied_records_never_appear_clear():
    assert "unit_snapshot_missing" in preview(units_by_id={}).holds
    assert "sale_snapshot_missing" in preview(sales_by_id={}).holds
    assert "carton_snapshot_missing" in preview(cartons_by_id={}).holds
    assert "packing_snapshot_missing" in preview(packing_by_unit={}).holds
    assert "shipment_snapshot_missing" in preview(shipments_by_unit={}).holds
    duplicate_unit = preview(units_by_id={UNIT: [UnitSnapshot(UNIT, "Sold"), UnitSnapshot(UNIT, "Sold")]})
    assert "unit_identity_ambiguous" in duplicate_unit.holds


def test_existing_active_shipment_and_mismatched_history_block():
    claim = ShipmentClaim(SHIPMENT, SALE, CARTON, UNIT, "ready")
    assert "active_shipment_exists" in preview(shipments_by_unit={UNIT: [claim]}).holds
    failed_other_sale = ShipmentClaim(SHIPMENT, OTHER_SALE, CARTON, UNIT, "failed")
    assert "shipment_link_ambiguous" in preview(shipments_by_unit={UNIT: [failed_other_sale]}).holds


def test_nullable_tracking_is_allowed_but_orphan_tracking_and_failed_state_hold():
    assert preview(request(carrier="Carrier B", service=None, tracking=None)).ready_for_recording
    assert "carrier_missing_for_tracking" in preview(request(tracking="1Z12345678")).holds
    assert "carrier_missing_for_handoff" in preview(request(state="handed_to_carrier")).holds
    assert "shipment_needs_review" in preview(request(state="failed")).holds


@pytest.mark.parametrize("field,value", [
    ("inventory_id", "INV-000000"), ("sale_id", "sale-1"),
    ("carton_id", OTHER_CARTON.upper()), ("state", "automatically_delivered"),
    ("carrier", "buyer@example.com"), ("service", "123 Main St, Toronto"),
    ("tracking", "123 Main St"),
])
def test_untrusted_or_personal_input_is_rejected(field, value):
    with pytest.raises(ValueError):
        preview(request(**{field: value}))


def test_snapshot_shape_is_bounded_and_must_be_exact_type():
    with pytest.raises(ValueError, match="bounded copied"):
        preview(units_by_id={UNIT: [dict(inventory_id=UNIT)]})
    with pytest.raises(ValueError, match="bounded copied"):
        preview(shipments_by_unit={UNIT: [ShipmentClaim(SHIPMENT, SALE, CARTON, UNIT, "failed")] * 101})
