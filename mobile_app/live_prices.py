"""Live StockX prices for one size (legacy market lookup's ask, bid, Flex and Beat US).

One read-only market-data GET per product size, cached for five minutes.
Amounts stay Decimal strings in CAD; anything missing or unreadable is null,
never zero. StockX's sellFasterAmount is not shown: it is not a sale price.
"""
from __future__ import annotations

from dataclasses import replace
import re
import threading
import time
from uuid import UUID

import requests

IDENTIFIER = re.compile(r"[A-Za-z0-9-]{1,80}\Z")
CACHE_SECONDS = 300


def _amount(value):
    return None if value is None else format(value, "f")


def _verified_market(data, product_id, variant_id):
    from services.stockx_selling import parse_market_data, parse_money

    if (not isinstance(data, dict) or data.get("productId", product_id) != product_id
            or data.get("variantId", variant_id) != variant_id):
        raise ValueError("StockX did not verify this product and size.")
    if not isinstance(data.get("currencyCode"), str) or data["currencyCode"].upper() != "CAD":
        raise ValueError("StockX did not return CAD prices.")
    try:
        market = parse_market_data(data, product_id, variant_id)
    except (TypeError, AttributeError):
        raise ValueError("StockX returned unreadable live prices.") from None
    # Some markets use top-level asks, others put them in the market blocks.
    return replace(market,
                   standard=replace(market.standard, lowest_ask=market.standard.lowest_ask or parse_money(data.get("lowestAskAmount"))),
                   flex=replace(market.flex, lowest_ask=market.flex.lowest_ask or parse_money(data.get("flexLowestAskAmount"))))


class StockxLivePrices:
    def __init__(self, *, headers, get=None, clock=time.monotonic):
        if not callable(headers) or (get is not None and not callable(get)):
            raise ValueError("Inject the StockX header and GET callables.")
        self._headers, self._get, self._clock = headers, get, clock
        self._cache: dict[tuple[str, str], tuple[float, dict]] = {}
        self._lock = threading.Lock()

    def read(self, product_id, variant_id):
        if not all(isinstance(value, str) and IDENTIFIER.fullmatch(value) for value in (product_id, variant_id)):
            raise ValueError("Use the matched StockX product and size.")
        key, now = (product_id, variant_id), self._clock()
        with self._lock:
            saved = self._cache.get(key)
            if saved is not None and now - saved[0] < CACHE_SECONDS:
                return dict(saved[1])
        market = self._market_data(product_id, variant_id)
        prices = {
            "currency": "CAD",
            "lowest_ask": _amount(market.standard.lowest_ask),
            "highest_bid": None if market.highest_bid_unreadable else _amount(market.highest_bid),
            "flex_lowest_ask": _amount(market.flex.lowest_ask),
            "beat_us": _amount(market.flex.beat_us),
        }
        with self._lock:
            self._cache[key] = (now, prices)
        return dict(prices)

    def _market_data(self, product_id, variant_id):
        from services.stockx import stockx_get

        get = self._get or stockx_get
        url = f"https://api.stockx.com/v2/catalog/products/{product_id}/variants/{variant_id}/market-data"
        try:
            response = get(url, headers=self._headers(), params={"currencyCode": "CAD"},
                           timeout=(3, 5), allow_redirects=False, max_attempts=1)
            if response.status_code != 200:
                raise ValueError
            data = response.json()
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            raise ValueError("StockX live prices are unavailable.") from None
        return _verified_market(data, product_id, variant_id)


class CopiedStockxLivePrices(StockxLivePrices):
    """One fixed GET using the catalog's read-only headers; no selling writer."""

    def read(self, product_id, variant_id):
        try:
            if any(not isinstance(value, str) or str(UUID(value)) != value
                   for value in (product_id, variant_id)):
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Use the matched StockX product and size.") from None
        return super().read(product_id, variant_id)

    def _market_data(self, product_id, variant_id):
        get = self._get or requests.get
        headers = self._headers()
        url = ("https://api.stockx.com/v2/catalog/products/" + product_id +
               "/variants/" + variant_id + "/market-data")
        try:
            response = get(url, headers=headers, params={"currencyCode": "CAD"},
                           timeout=(3, 6), allow_redirects=False)
            if response.status_code == 401:
                current = self._headers()
                if current.get("Authorization") != headers.get("Authorization"):
                    response = get(url, headers=current, params={"currencyCode": "CAD"},
                                   timeout=(3, 6), allow_redirects=False)
            if response.status_code != 200:
                raise ValueError
            data = response.json()
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            raise ValueError("StockX live prices are unavailable.") from None
        return _verified_market(data, product_id, variant_id)
