"""Read-only StockX listings, payouts and market data for the repricer.

Nothing here writes to StockX: the reader only issues GET requests. Every
request goes through ``stockx_get`` (the process-wide 1 request/second throttle
that also honors Retry-After) and counts against a per-run budget. A failed or
partial read raises ``StockxReadError`` so the repricer holds instead of acting
on incomplete data.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Callable

import requests

from services.inventory_repository import to_money
from services.stockx import BASE_URL, REQUEST_TIMEOUT_SECONDS, get_headers, stockx_get, wait_for_stockx_slot
from uuid import UUID


CURRENCY_CODE = "CAD"
ACTIVE_STATUS = "ACTIVE"
# The only listing statuses that mean the listing is gone and its pair is free.
# Any other status (blank, unknown) is held and reported, never guessed.
FREE_LISTING_STATUSES = frozenset({"INACTIVE", "DELETED", "CANCELED"})
LISTINGS_PAGE_SIZE = 100
# A guard against an API that keeps reporting another page.
MAX_LISTING_PAGES = 50
MARKET_BLOCKS = {"STANDARD": "standardMarketData", "FLEX": "flexMarketData"}


class StockxReadError(RuntimeError):
    """A StockX read failed; the caller must hold rather than guess."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class StockxBudgetExceeded(StockxReadError):
    """The run used its whole request budget."""


@dataclass(frozen=True)
class Listing:
    listing_id: str
    status: str
    amount: Decimal | None
    currency_code: str
    inventory_type: str
    product_id: str
    variant_id: str
    style_code: str
    size: str
    product_name: str
    # Missing or unreadable fields; a listing with problems is never repriced.
    problems: tuple[str, ...] = ()
    updated_at: str = ""


@dataclass(frozen=True)
class PayoutAdjustment:
    adjustment_type: str
    amount: Decimal | None
    percentage: Decimal | None


@dataclass(frozen=True)
class ListingPayout:
    total_payout: Decimal | None
    sale_price: Decimal | None
    total_adjustments: Decimal | None
    currency_code: str
    adjustments: tuple[PayoutAdjustment, ...]


@dataclass(frozen=True)
class MarketBlock:
    beat_us: Decimal | None
    lowest_ask: Decimal | None


@dataclass(frozen=True)
class VariantMarketData:
    product_id: str
    variant_id: str
    currency_code: str
    standard: MarketBlock
    flex: MarketBlock
    # None when nobody is bidding (StockX sends null).
    highest_bid: Decimal | None = None
    # StockX sent a highest bid that can't be read: not the same as no bids.
    highest_bid_unreadable: bool = False

    def block_for(self, inventory_type: str) -> MarketBlock | None:
        """The market block that matches a listing's inventory type, if any."""
        if inventory_type == "STANDARD":
            return self.standard
        if inventory_type == "FLEX":
            return self.flex
        return None


class StockxSellingReader:
    def __init__(
        self,
        *,
        max_requests: int,
        get: Callable = stockx_get,
        patch: Callable = requests.patch,
        headers: Callable[[], dict] = get_headers,
    ):
        self.max_requests = max_requests
        self.requests_made = 0
        self._get = get
        self._patch = patch
        self._headers = headers
        self._market_data: dict[tuple[str, str], VariantMarketData] = {}

    def active_listings(self) -> list[Listing]:
        return [parse_listing(item) for item in self.listing_items(ACTIVE_STATUS)]

    def listing_items(self, statuses: str) -> list[dict]:
        """Every page of raw listings with the given comma-separated statuses."""

        items: list[dict] = []
        for page_number in range(1, MAX_LISTING_PAGES + 1):
            data = self._request(
                "/selling/listings",
                {
                    "listingStatuses": statuses,
                    "pageNumber": page_number,
                    "pageSize": LISTINGS_PAGE_SIZE,
                },
            )
            items.extend(item for item in data.get("listings") or [] if isinstance(item, dict))
            if not data.get("hasNextPage"):
                return items
        raise StockxReadError(f"Listings ({statuses}) exceeded {MAX_LISTING_PAGES} pages")

    def orders(self, path: str, params: dict) -> list[dict]:
        """Every page of an order listing (``/selling/orders/history`` or ``/active``)."""

        orders: list[dict] = []
        for page_number in range(1, MAX_LISTING_PAGES + 1):
            data = self._request(
                path,
                {**params, "pageNumber": page_number, "pageSize": LISTINGS_PAGE_SIZE},
            )
            orders.extend(item for item in data.get("orders") or [] if isinstance(item, dict))
            if not data.get("hasNextPage"):
                return orders
        raise StockxReadError(f"{path} exceeded {MAX_LISTING_PAGES} pages")

    def order(self, order_number: str) -> dict:
        return self._request(f"/selling/orders/{order_number}")

    def listing(self, listing_id: str) -> dict:
        return self._request(f"/selling/listings/{listing_id}")

    def listing_operation(self, listing_id: str, operation_id: str) -> dict:
        return self._request(f"/selling/listings/{listing_id}/operations/{operation_id}")

    def update_listing_once(self, listing_id: str, amount: Decimal) -> dict:
        """Submit one CAD price decrease. Never retry an uncertain PATCH."""
        try:
            if str(UUID(listing_id)) != listing_id or amount <= 0 or amount != amount.to_integral_value():
                raise ValueError
        except (TypeError, ValueError, AttributeError):
            raise ValueError("A canonical listing ID and whole-dollar ask are required.") from None
        if self.requests_made >= self.max_requests:
            raise StockxBudgetExceeded(f"StockX request budget of {self.max_requests} used up")
        self.requests_made += 1
        wait_for_stockx_slot()
        try:
            response = self._patch(
                f"{BASE_URL}/selling/listings/{listing_id}",
                headers=self._headers(),
                json={"amount": format(amount, "f"), "currencyCode": CURRENCY_CODE},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except requests.RequestException:
            raise StockxReadError("Listing update outcome is uncertain; it will not be retried automatically.") from None
        if response.status_code != 200:
            raise StockxReadError(f"Listing update returned HTTP {response.status_code}; it will not be retried automatically.")
        try:
            operation = response.json()
            if (not isinstance(operation, dict) or operation.get("listingId") != listing_id
                    or operation.get("operationType") != "UPDATE"
                    or str(UUID(operation.get("operationId"))) != operation.get("operationId")
                    or operation.get("operationStatus") not in {"PENDING", "SUCCEEDED", "FAILED"}):
                raise ValueError
            return operation
        except (ValueError, TypeError, AttributeError):
            raise StockxReadError("Listing update response is uncertain; it will not be retried automatically.") from None

    def listing_payout(self, listing_id: str) -> ListingPayout | None:
        return parse_payout(self.listing(listing_id).get("payout"))

    def market_data(self, product_id: str, variant_id: str) -> VariantMarketData:
        """Market data for one variant, fetched at most once per reader (run)."""

        key = (product_id, variant_id)
        if key not in self._market_data:
            data = self._request(
                f"/catalog/products/{product_id}/variants/{variant_id}/market-data",
                {"currencyCode": CURRENCY_CODE},
            )
            self._market_data[key] = parse_market_data(data, product_id, variant_id)
        return self._market_data[key]

    def fresh_market_data(self, product_id: str, variant_id: str) -> VariantMarketData:
        """Bypass the run cache immediately before a live price change."""
        data = self._request(
            f"/catalog/products/{product_id}/variants/{variant_id}/market-data",
            {"currencyCode": CURRENCY_CODE},
        )
        return parse_market_data(data, product_id, variant_id)

    def _count_retries(self, outcome) -> None:
        """stockx_get may retry (429, 401, network); every attempt counts."""
        attempts = getattr(outcome, "stockx_attempts", 1)
        if isinstance(attempts, int) and attempts > 1:
            self.requests_made += attempts - 1

    def _request(self, path: str, params: dict | None = None) -> dict:
        if self.requests_made >= self.max_requests:
            raise StockxBudgetExceeded(
                f"StockX request budget of {self.max_requests} used up"
            )
        remaining = self.max_requests - self.requests_made
        self.requests_made += 1
        try:
            response = self._get(
                f"{BASE_URL}{path}", headers=self._headers(), params=params, max_attempts=remaining,
            )
        except requests.RequestException as exc:
            self._count_retries(exc)
            # A network failure is a failed read like any other: the caller holds
            # that size or listing. Only budget exhaustion stops a whole run.
            raise StockxReadError(f"GET {path} failed: {type(exc).__name__}: {exc}") from exc
        self._count_retries(response)
        if response.status_code != 200:
            body = " ".join(str(response.text or "").split())[:200]
            raise StockxReadError(f"GET {path} returned {response.status_code}: {body}", status_code=response.status_code)
        try:
            data = response.json()
        except ValueError:
            raise StockxReadError(f"GET {path} did not return JSON") from None
        if not isinstance(data, dict):
            raise StockxReadError(f"GET {path} returned an unexpected shape")
        return data


def parse_listing(item: dict) -> Listing:
    product = item.get("product") or {}
    variant = item.get("variant") or {}
    values = {
        "listing_id": text(item.get("listingId")),
        "status": text(item.get("status")).upper(),
        "currency_code": text(item.get("currencyCode")).upper(),
        "inventory_type": text(item.get("inventoryType")).upper(),
        "product_id": text(product.get("productId")),
        "variant_id": text(variant.get("variantId")),
        "style_code": text(product.get("styleId")).upper(),
        "size": text(variant.get("variantValue")),
        "product_name": text(product.get("productName")),
        "updated_at": text(item.get("updatedAt")),
    }
    amount = parse_money(item.get("amount"))
    labels = {
        "listing_id": "listingId",
        "status": "status",
        "currency_code": "currencyCode",
        "inventory_type": "inventoryType",
        "product_id": "productId",
        "variant_id": "variantId",
    }
    problems = [f"missing {label}" for name, label in labels.items() if not values[name]]
    if amount is None:
        problems.append("missing or unreadable amount")
    return Listing(amount=amount, problems=tuple(problems), **values)


def parse_payout(payout: dict | None) -> ListingPayout | None:
    if not isinstance(payout, dict):
        return None
    adjustments = tuple(
        PayoutAdjustment(
            adjustment_type=text(item.get("adjustmentType")),
            amount=parse_money(item.get("amount")),
            percentage=parse_decimal(item.get("percentage")),
        )
        for item in payout.get("adjustments") or []
        if isinstance(item, dict)
    )
    return ListingPayout(
        total_payout=parse_money(payout.get("totalPayout")),
        sale_price=parse_money(payout.get("salePrice")),
        total_adjustments=parse_money(payout.get("totalAdjustments")),
        currency_code=text(payout.get("currencyCode")).upper(),
        adjustments=adjustments,
    )


def parse_market_data(data: dict, product_id: str, variant_id: str) -> VariantMarketData:
    def block(name: str) -> MarketBlock:
        values = data.get(name) or {}
        return MarketBlock(
            beat_us=parse_money(values.get("beatUS")),
            lowest_ask=parse_money(values.get("lowestAsk")),
        )

    return VariantMarketData(
        product_id=product_id,
        variant_id=variant_id,
        # Values come in the requested currency; an explicit other currency is kept
        # so the repricer can hold on the mismatch.
        currency_code=text(data.get("currencyCode")).upper() or CURRENCY_CODE,
        standard=block(MARKET_BLOCKS["STANDARD"]),
        flex=block(MARKET_BLOCKS["FLEX"]),
        highest_bid=parse_money(data.get("highestBidAmount")),
        highest_bid_unreadable=(
            text(data.get("highestBidAmount")) != "" and parse_money(data.get("highestBidAmount")) is None
        ),
    )


def parse_decimal(value) -> Decimal | None:
    """StockX sends numbers as strings or null. Anything unreadable is None."""
    if value is None or isinstance(value, bool) or str(value).strip() == "":
        return None
    try:
        amount = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return amount if amount.is_finite() else None


def parse_money(value) -> Decimal | None:
    amount = parse_decimal(value)
    return to_money(amount) if amount is not None else None


def text(value) -> str:
    return "" if value is None else str(value).strip()
