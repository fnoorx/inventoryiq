"""Pure direct/private sale preview never writes or invents missing money."""

from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from mobile_app.direct_sale_preview import (
    CartonClaim, DirectSaleRequest, InactiveListingVerification, ListingSnapshot, SaleClaim, UnitSnapshot,
    preview_direct_sale,
)


ID = "INV-000001"
OTHER = "INV-000002"
NOW = datetime(2026, 11, 15, 20, 0, tzinfo=timezone.utc)
READ_ID = "11111111111141118111111111111111"


def request(**changes):
    return DirectSaleRequest(inventory_id=ID, sold_at="2026-11-15T14:30:00-05:00",
                             item_price=Decimal("200.00"), **changes)


def snapshots(*, unit=None, cartons=(), sales=(), listings=()):
    return {
        "units_by_id": {ID: [unit or UnitSnapshot(ID, "Inventory", Decimal("120.00"))]},
        "cartons_by_id": {ID: list(cartons)},
        "sales_by_id": {ID: list(sales)},
        "listings_by_id": {ID: list(listings)},
    }


def preview(sale=None, **copied):
    return preview_direct_sale(sale or request(), now=NOW, **(copied or snapshots()))


def verified(*, observed_at=None, status="INACTIVE", source="stockx_authenticated_get",
             inventory_id=ID, listing_id="listing-one", read_id=READ_ID):
    return InactiveListingVerification(inventory_id, listing_id, status,
        (observed_at or NOW).isoformat(), source, read_id)


def test_clean_direct_sale_keeps_unknown_amounts_nullable_and_no_buyer_pii():
    result = preview()
    assert result.ready_for_confirmation is True and result.holds == ()
    assert result.channel == "direct" and result.currency == "CAD"
    assert result.item_price == "200.00" and result.total_cost == "120.00"
    assert result.platform_fee is None and result.processing_fee is None
    assert result.shipping_charged is None and result.postage_paid is None
    assert result.sales_tax is None and result.net_received is None and result.profit is None
    assert not any("buyer" in key or "address" in key for key in asdict(result))


def test_exact_decimal_amounts_stay_separate_without_guessing_net_or_profit():
    sale = DirectSaleRequest(ID, "2026-11-15T14:30:00-05:00", "200.50",
        platform_fee="0", processing_fee=Decimal("3.25"), shipping_charged="15.00",
        postage_paid=Decimal("12.40"), sales_tax="0.00")
    result = preview(sale)
    assert (result.item_price, result.platform_fee, result.processing_fee,
            result.shipping_charged, result.postage_paid, result.sales_tax) == (
                "200.50", "0.00", "3.25", "15.00", "12.40", "0.00")
    assert result.net_received is None and result.profit is None


def test_direct_profit_uses_manually_entered_net_once_without_deducting_fees_again():
    sale = DirectSaleRequest(ID, "2026-11-15T14:30:00-05:00", "200.00",
        net_received="173.00", platform_fee="10.00", processing_fee="3.00",
        shipping_charged="15.00", postage_paid="12.00", sales_tax="26.00")
    result = preview(sale)
    assert result.item_price == "200.00"
    assert result.net_received == "173.00"
    assert result.total_cost == "120.00"
    assert result.profit == "53.00"
    assert result.ready_for_confirmation is True


@pytest.mark.parametrize(("net", "profit"), [
    ("120.00", "0.00"), ("0.00", "-120.00"), ("-5.50", "-125.50"),
    (Decimal("100.25"), "-19.75"),
])
def test_signed_net_received_produces_exact_profit_including_loss(net, profit):
    sale = DirectSaleRequest(ID, "2026-11-15T14:30:00-05:00", "200.00", net_received=net)
    assert preview(sale).profit == profit


@pytest.mark.parametrize("bad", [1.25, True, "1.001", "-1.001", "N/A", "", "1e2", "-1,000.00"])
def test_invalid_net_received_never_becomes_zero_or_rounded(bad):
    sale = DirectSaleRequest(ID, "2026-11-15T14:30:00-05:00", "200.00", net_received=bad)
    with pytest.raises(ValueError, match="CAD"):
        preview(sale)


def test_missing_cost_leaves_known_net_received_but_no_profit():
    sale = DirectSaleRequest(ID, "2026-11-15T14:30:00-05:00", "200.00", net_received="173.00")
    result = preview(sale, **snapshots(unit=UnitSnapshot(ID, "Inventory", None)))
    assert result.net_received == "173.00" and result.total_cost is None
    assert result.profit is None and "cost_missing" in result.holds


@pytest.mark.parametrize("bad", [0, -1, 1.25, True, "-1", "1.001", "N/A", "", "1e2", "1,000.00"])
def test_invalid_item_price_never_becomes_zero_or_float(bad):
    sale = DirectSaleRequest(ID, "2026-11-15T14:30:00-05:00", bad)
    with pytest.raises(ValueError, match="CAD|positive"):
        preview(sale)


def test_missing_cost_and_price_are_explicit_holds():
    sale = DirectSaleRequest(ID, "2026-11-15T14:30:00-05:00", None)
    result = preview(sale, **snapshots(unit=UnitSnapshot(ID, "Inventory", None)))
    assert result.ready_for_confirmation is False
    assert set(result.holds) == {"item_price_missing", "cost_missing"}
    assert result.item_price is None and result.total_cost is None


@pytest.mark.parametrize("status", ["Sold", "Pending", "On Hold", "Personal", "Consigned", ""])
def test_non_inventory_status_blocks_direct_sale(status):
    result = preview(request(), **snapshots(unit=UnitSnapshot(ID, status, "120.00")))
    assert result.ready_for_confirmation is False and "unit_not_available" in result.holds


def test_identity_hold_and_missing_or_duplicate_unit_snapshot_block():
    held = preview(request(), **snapshots(unit=UnitSnapshot(
        ID, "Inventory", "120.00", identity_hold="duplicate identity under review")))
    assert "unit_identity_hold" in held.holds
    missing = snapshots(); del missing["units_by_id"][ID]
    assert "unit_snapshot_missing" in preview(request(), **missing).holds
    duplicate = snapshots()
    duplicate["units_by_id"][ID].append(UnitSnapshot(ID, "Inventory", "120.00"))
    assert "unit_identity_ambiguous" in preview(request(), **duplicate).holds
    wrong = snapshots(unit=UnitSnapshot(OTHER, "Inventory", "120.00"))
    assert "unit_identity_ambiguous" in preview(request(), **wrong).holds


def test_open_carton_or_sale_claim_blocks_and_cancelled_removed_do_not():
    packed = preview(request(), **snapshots(cartons=[CartonClaim(ID, "carton-one", "packed")]))
    assert "unit_in_carton" in packed.holds
    sold = preview(request(), **snapshots(sales=[SaleClaim(ID, "sale-one", "sold")]))
    assert "unit_in_sale" in sold.holds
    open_sale = preview(request(), **snapshots(sales=[SaleClaim(ID, "sale-one", "open")]))
    assert "unit_in_sale" in open_sale.holds
    clear = preview(request(), **snapshots(
        cartons=[CartonClaim(ID, "carton-one", "removed")],
        sales=[SaleClaim(ID, "sale-one", "cancelled")]))
    assert clear.ready_for_confirmation is True


def test_active_unknown_and_unverified_inactive_linked_listing_require_review():
    unit = UnitSnapshot(ID, "Inventory", "120.00", stockx_listing_id="listing-one")
    for state in ("active", "unknown", "inactive"):
        result = preview(request(), **snapshots(
            unit=unit, listings=[ListingSnapshot(ID, "listing-one", state)]))
        assert result.ready_for_confirmation is False
        assert ("active_stockx_listing" in result.holds) is (state == "active")
        assert ("listing_verification_missing" in result.holds) is (state == "inactive")
    absent = preview(request(), **snapshots(unit=unit))
    assert "listing_identity_ambiguous" in absent.holds


def test_one_minute_authenticated_inactive_listing_read_allows_preview_only():
    unit = UnitSnapshot(ID, "Inventory", "120.00", stockx_listing_id="listing-one")
    for age in (0, 60):
        observation = verified(observed_at=NOW - timedelta(seconds=age))
        result = preview(request(), **snapshots(unit=unit, listings=[
            ListingSnapshot(ID, "listing-one", "inactive", observation)]))
        assert result.ready_for_confirmation is True and result.holds == ()
        assert result.net_received is None and result.profit is None
    stale = verified(observed_at=NOW - timedelta(seconds=61))
    result = preview(request(), **snapshots(unit=unit, listings=[
        ListingSnapshot(ID, "listing-one", "inactive", stale)]))
    assert result.ready_for_confirmation is False
    assert "listing_verification_stale" in result.holds


@pytest.mark.parametrize("changes", [
    {"inventory_id": OTHER}, {"listing_id": "other-listing"},
    {"status": "ACTIVE"}, {"source": "manual"},
    {"read_id": "not-a-uuid"},
    {"observed_at": NOW + timedelta(seconds=1)},
])
def test_mismatched_manual_future_or_bad_read_evidence_is_rejected(changes):
    unit = UnitSnapshot(ID, "Inventory", "120.00", stockx_listing_id="listing-one")
    observation = verified(**changes)
    result = preview(request(), **snapshots(unit=unit, listings=[
        ListingSnapshot(ID, "listing-one", "inactive", observation)]))
    assert result.ready_for_confirmation is False
    assert "listing_verification_invalid" in result.holds


def test_active_listing_cannot_be_overridden_by_inactive_evidence():
    unit = UnitSnapshot(ID, "Inventory", "120.00", stockx_listing_id="listing-one")
    result = preview(request(), **snapshots(unit=unit, listings=[
        ListingSnapshot(ID, "listing-one", "active", verified())]))
    assert result.ready_for_confirmation is False
    assert "active_stockx_listing" in result.holds


def test_missing_claim_snapshots_and_mismatched_ids_never_mean_clear():
    missing = snapshots()
    del missing["cartons_by_id"][ID], missing["sales_by_id"][ID], missing["listings_by_id"][ID]
    assert set(preview(request(), **missing).holds) == {
        "carton_snapshot_missing", "sale_snapshot_missing", "listing_snapshot_missing"}
    wrong = snapshots(cartons=[CartonClaim(OTHER, "carton-one", "removed")],
        sales=[SaleClaim(OTHER, "sale-one", "cancelled")],
        listings=[ListingSnapshot(OTHER, "listing-one", "inactive")])
    assert {"carton_identity_ambiguous", "sale_identity_ambiguous",
            "listing_identity_ambiguous"} <= set(preview(request(), **wrong).holds)


def test_time_zone_currency_and_request_shape_are_explicit():
    with pytest.raises(ValueError, match="time zone"):
        preview(DirectSaleRequest(ID, "2026-11-15T14:30:00", "200.00"))
    with pytest.raises(ValueError, match="CAD only"):
        preview(DirectSaleRequest(ID, "2026-11-15T14:30:00-05:00", "200.00", currency="USD"))
    with pytest.raises(TypeError):
        DirectSaleRequest(ID, "2026-11-15T14:30:00-05:00", "200.00", buyer_address="private")
    with pytest.raises(ValueError, match="inventory ID"):
        preview(DirectSaleRequest("INV-000000", "2026-11-15T14:30:00-05:00", "200.00"))
    with pytest.raises(ValueError, match="aware preview time"):
        preview_direct_sale(request(), now=datetime(2026, 11, 15, 20, 0), **snapshots())
