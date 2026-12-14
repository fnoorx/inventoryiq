"""Synthetic StockX seller data so the phone preview can show repricer controls.

Everything here is deterministic fake data. It never imports or constructs the
real StockX selling reader or a real Sheet, and the units live only in memory
(they are not written to the preview inventory). Review and confirm run the
real guarded decision/write path against these fakes, so the preview never
changes a real listing, price or Sheet row. The saved run log goes to the
preview's own isolated test database.
"""

from __future__ import annotations

from decimal import Decimal

from services.inventory_repository import InventoryUnit
from services.repricer_fees import payout_for_ask
from services.stockx_selling import (
    Listing, ListingPayout, MarketBlock, StockxBudgetExceeded, StockxReadError, VariantMarketData,
)

UPDATED_AT = "2026-10-14T12:00:00Z"
# (inventory id, listing id, style, name, size, cost, ask, rival lowest ask)
SYNTHETIC = (
    ("INV-9000001", "91000000-0000-4000-8000-000000000001", "ZZ0001-903", "Synthetic ModelA Low", "10",
     "50.00", "150", "140"),
    ("INV-9000002", "91000000-0000-4000-8000-000000000002", "ZZ0024-903", "Synthetic Runner", "9",
     "90.00", "210", "200"),
    ("INV-9000003", "91000000-0000-4000-8000-000000000003", "ZZ0039-901", "Synthetic Court", "11",
     "70.00", "160", "150"),
)


def operation_id(index: int) -> str:
    return f"92000000-0000-4000-8000-{index:012d}"


class FakePreviewSheet:
    """Read-only copy of the synthetic inventory IDs (one row each)."""

    def __init__(self, ids):
        self.rows = [["Inventory ID"], *([inventory_id] for inventory_id in ids)]

    def get_all_values(self):
        return [list(row) for row in self.rows]


class FakePreviewRepository:
    def __init__(self, units):
        self._units = list(units)

    def list_units(self):
        return list(self._units)

    def get(self, inventory_id):
        return next((unit for unit in self._units if unit.inventory_id == inventory_id), None)


class FakePreviewSelling:
    """Deterministic stand-in for StockxSellingReader with a request budget."""

    def __init__(self, rows=SYNTHETIC, budget=200):
        self.requests_made, self.budget = 0, budget
        self._rows = {row[1]: {"index": i + 1, "ask": Decimal(row[6]), "rival": Decimal(row[7]),
                                "style": row[2], "name": row[3], "size": row[4], "variant": f"SV{i + 1}",
                                "product": f"SP{i + 1}"} for i, row in enumerate(rows)}
        self._by_variant = {(r["product"], r["variant"]): lid for lid, r in self._rows.items()}
        self.patches, self._operations = [], {}

    def _count(self):
        self.requests_made += 1
        if self.requests_made > self.budget:
            raise StockxBudgetExceeded("preview request budget used")

    def active_listings(self):
        self._count()
        return [Listing(
            listing_id=lid, status="ACTIVE", amount=row["ask"], currency_code="CAD",
            inventory_type="STANDARD", product_id=row["product"], variant_id=row["variant"],
            style_code=row["style"], size=row["size"], product_name=row["name"], updated_at=UPDATED_AT,
        ) for lid, row in self._rows.items()]

    def market_data(self, product_id, variant_id):
        self._count()
        lid = self._by_variant.get((product_id, variant_id))
        if lid is None:
            raise StockxReadError("synthetic market data was not found")
        row = self._rows[lid]
        lowest = min(row["ask"], row["rival"])  # Our own lowest ask counts as the market's lowest.
        standard = MarketBlock(beat_us=lowest - 1, lowest_ask=lowest)
        return VariantMarketData(product_id, variant_id, "CAD", standard, MarketBlock(None, None))

    fresh_market_data = market_data

    def listing_payout(self, listing_id):
        self._count()
        row = self._rows[listing_id]
        return ListingPayout(payout_for_ask(row["ask"], "STANDARD"), None, None, "CAD", ())

    def listing(self, listing_id):
        self._count()
        row = self._rows[listing_id]
        operation = self._operations.get(listing_id)
        return {
            "listingId": listing_id, "status": "ACTIVE", "amount": str(row["ask"]), "currencyCode": "CAD",
            "inventoryType": "STANDARD",
            "product": {"productId": row["product"], "styleId": row["style"], "productName": row["name"]},
            "variant": {"variantId": row["variant"], "variantValue": row["size"]},
            "updatedAt": UPDATED_AT,
            "lastOperation": {"operationId": operation or operation_id(row["index"]),
                              "operationStatus": "SUCCEEDED"},
        }

    def update_listing_once(self, listing_id, amount):
        self._count()
        row = self._rows[listing_id]
        self.patches.append((listing_id, amount))  # Fake only; no network exists here.
        row["ask"] = Decimal(amount)
        self._operations[listing_id] = operation_id(row["index"] + 100 + len(self.patches))
        return {"operationId": self._operations[listing_id], "operationStatus": "SUCCEEDED"}

    def listing_operation(self, listing_id, operation_id_):
        self._count()
        return {"listingId": listing_id, "operationId": operation_id_, "operationType": "UPDATE",
                "operationStatus": "SUCCEEDED"}


def synthetic_units(rows=SYNTHETIC):
    return [InventoryUnit(
        inventory_id=inv, location="SYN", purchase_date="11/01/2026", item_type="Footwear",
        style_code=style, product_name=name, size=size, price_paid=Decimal(cost), total_cost=Decimal(cost),
        status="Inventory", source_identifier="", stockx_product_id="", stockx_variant_id="",
        sheet_row=None, sheet_sync_status="synced", sheet_sync_error=None, source_message_id=None,
        created_at="", updated_at="", sheet_synced_at=None, stockx_listing_id=listing,
    ) for inv, listing, style, name, size, cost, _ask, _rival in rows]


def preview_app_repricer(database_path):
    """Isolated AppRepricer over fake StockX data; the log is the preview's test database."""
    from mobile_app.repricer_app_routes import AppRepricer
    from services.repricer_log import RepricerLog

    units = synthetic_units()
    return AppRepricer(
        scope="isolated_test", repository=FakePreviewRepository(units),
        log=RepricerLog(database_path), reader=FakePreviewSelling(),
        sheet=FakePreviewSheet([unit.inventory_id for unit in units]), sleep=lambda _: None)
