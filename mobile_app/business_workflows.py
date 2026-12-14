"""Production app workflows on the shared database and the guarded live Sheet.

Edit/Undo, Delete/Restore, receiving, direct sales, cartons and shipments use
the same reviewed controllers as the local copy, with scope ``business``:

- Sheet access goes through ``LiveSalesSheet`` (shared inventory job lock,
  whole-tab checks before and after, Profit/Margin never written).
- Linked StockX listings are checked with real read-only GETs; nothing here
  creates, changes or deletes a listing.
- An Edit is written to the Sheet right after it is saved, by the bot's own
  ID-based pending-field writer. If that fails the fields stay pending and the
  daily sync or Operations retry writes them later.

Price exceptions (they change StockX asks) and single-unit sync fixes stay in
the local copy only.
"""
from __future__ import annotations

from mobile_app.inventory_edits import IsolatedInventoryEdits
from mobile_app.workflow_storage import validate_copied_workflow_sheet

WORKFLOW_NAMES = frozenset({"inventory_edits", "inventory_lifecycle", "receiving",
                            "carton_packing", "direct_sales", "shipments"})


class BusinessInventoryEdits(IsolatedInventoryEdits):
    def __init__(self, *, sheet, **kwargs):
        super().__init__(**kwargs)
        if self.scope != "business":
            raise ValueError("Use the business scope for live edits.")
        validate_copied_workflow_sheet(sheet, self.scope)
        self.sheet = sheet

    def _flush(self, result):
        """Write this unit's pending fields now, verify its whole row, then mark it synced."""
        from services.phone_inventory import PhoneInventoryRepository
        from services.sheet_unit_writer import flush_pending
        from services.sheets import verify_inventory_mirror
        if result.get("mirror_state") != "pending":
            return result
        inventory_id = result["inventory_id"]
        repository = PhoneInventoryRepository.for_engine(self.engine)
        try:
            with self.sheet._lock:
                flush_pending(self.sheet, repository, [inventory_id])
                unit = repository.get(inventory_id)
                if unit is None or unit.pending_sheet_fields or unit.identity_hold:
                    return result  # still pending; the daily sync retries it
                row = verify_inventory_mirror(self.sheet, inventory_id, {
                    "location": unit.location, "purchase_date": unit.purchase_date, "status": unit.status,
                    "item_type": unit.item_type, "style_code": unit.style_code,
                    "product_name": unit.product_name, "size": unit.size, "price_paid": unit.price_paid,
                    "total_cost": unit.total_cost, "receipt_reference": unit.receipt_reference})
                repository.mark_sheet_synced(inventory_id, row)
        except Exception:
            return result  # still pending; the daily sync or Operations retry finishes it
        return {**result, "mirror_state": "synced"}

    def confirm(self, **kwargs):
        return self._flush(super().confirm(**kwargs))

    def confirm_undo(self, **kwargs):
        return self._flush(super().confirm_undo(**kwargs))


def stockx_listing_evidence():
    """Read-only listing GETs with the app's StockX token (refreshed first)."""
    from mobile_app.listing_evidence import StockxListingEvidence
    from services.stockx import get_headers, stockx_get
    from utils.stockx_api import ensure_valid_token

    def headers():
        ensure_valid_token()
        return get_headers()

    return StockxListingEvidence(get=stockx_get, headers=headers)


def build_business_workflows(engine, *, sheet=None, listing_reader=None):
    from mobile_app.cartons import IsolatedCartonPacking
    from mobile_app.direct_sales import IsolatedDirectSales
    from mobile_app.inventory_lifecycle import IsolatedInventoryLifecycle
    from mobile_app.isolated_receiving import IsolatedReceiving
    from mobile_app.live_sales_sheet import live_sales_sheet
    from mobile_app.shipments import IsolatedShipments

    sheet = live_sales_sheet() if sheet is None else sheet
    listing_reader = stockx_listing_evidence() if listing_reader is None else listing_reader
    common = dict(engine=engine, scope="business", test_database_path=None)
    return {
        "inventory_edits": BusinessInventoryEdits(**common, sheet=sheet),
        "inventory_lifecycle": IsolatedInventoryLifecycle(**common, sheet=sheet, listing_reader=listing_reader),
        "receiving": IsolatedReceiving(**common, sheet=sheet),
        "carton_packing": IsolatedCartonPacking(**common),
        "direct_sales": IsolatedDirectSales(**common, sheet=sheet, listing_reader=listing_reader),
        "shipments": IsolatedShipments(**common),
    }
