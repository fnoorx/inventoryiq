"""Seller-only CAD enrichment, separate from barcode identity and purchases."""

from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import json
import threading
import time

from services.stockx_market_history import (
    MarketHistoryError, MarketSale, MarketSnapshot, MarketSummary,
    _identifier, _image_url, get_product_market_data,
)


class StockxSellerMarket:
    def __init__(self, browser):
        self.browser = browser
        self.lock = threading.Lock()
        self.cache = {}

    def lookup(self, product, scope, *, deadline=None):
        if scope not in {"product", "size"}:
            raise MarketHistoryError("Choose product or size market data.")
        product_id = _identifier(product.get("product_id"))
        variant_id = _identifier(product.get("variant_id")) if scope == "size" else None
        size = product.get("variant_value") if scope == "size" else None
        if scope == "size" and (not isinstance(size, str) or not size.strip()):
            raise MarketHistoryError("The catalog did not identify this size.")
        key = (product_id, variant_id)
        with self.lock:
            cached = self.cache.get(key)
            if cached and cached[0] > time.monotonic():
                return deepcopy(cached[1])
            if deadline is not None and time.monotonic() >= deadline:
                raise MarketHistoryError("Seller market data did not fit within the request time limit. Retry shortly.")
            if deadline is not None and hasattr(self.browser, "read_with_deadline"):
                raw = self.browser.read_with_deadline(product, scope, deadline)
            else:
                raw = self.browser.read(product, scope)
            if (not isinstance(raw, dict) or raw.get("viewer_context") != "SELLER" or raw.get("currency") != "CAD"
                    or raw.get("market") != "CA" or _identifier(raw.get("product_id")) != product_id):
                raise MarketHistoryError("The source did not verify the seller market and product.")
            image = _image_url(raw.get("image_url"))
            replies = raw.get("replies")
            if not isinstance(replies, list) or len(replies) != 2:
                raise MarketHistoryError("StockX returned incomplete seller-market responses.")
            by_operation = {reply.get("operation"): reply for reply in replies if isinstance(reply, dict)}
            summary_data = self._reply(by_operation.get("GetProductMarketCards"), product_id, variant_id, "id")
            sales_data = self._reply(by_operation.get("GetProductMarketSalesByCondition"), product_id, variant_id, "productId")
            summary = self._summary(summary_data)
            snapshot = self._snapshot(raw, sales_data, product_id, variant_id, size, summary, image) if sales_data is not None else None
            report = get_product_market_data(product_id, size, timezone="America/Toronto", source=lambda **_: snapshot)
            report.update(image_url=image, market="CA", condition="new-and-verified", history_limit=50,
                          price_basis="Seller View ask price, not net payout")
            if snapshot is None:
                report["message"] = "StockX seller sales history is temporarily unavailable. Retry shortly."
                if summary is not None:
                    report["stockx_summary"] = {"sales_count": summary.sales_count,
                        "average_sale_price": summary.average_sale_price, "period": "StockX reporting window (not specified)"}
            else:
                report["message"] = "Observed sales from StockX's recent history. Full monthly coverage is not verified."
            # Never cache failures; successful observations are labelled with
            # their original fetch time and scoped by product AND variant.
            if snapshot is not None:
                self.cache[key] = (time.monotonic() + 300, deepcopy(report))
                while len(self.cache) > 64:
                    self.cache.pop(next(iter(self.cache)))
            return report

    @staticmethod
    def _reply(reply, product_id, variant_id, id_field):
        if not isinstance(reply, dict):
            raise MarketHistoryError("A seller-market operation is missing.")
        variables = reply.get("variables", {})
        if (variables.get("viewerContext") != "SELLER" or variables.get("currencyCode") != "CAD"
                or variables.get("market") != "CA" or variables.get("condition") != "new-and-verified"
                or variables.get("isVariant") is not (variant_id is not None)
                or variables.get(id_field) != (variant_id or product_id)):
            raise MarketHistoryError("StockX market data belongs to a different view or size.")
        if reply.get("status") != 200 or not isinstance(reply.get("text"), str):
            return None
        try:
            payload = json.loads(reply["text"], parse_float=Decimal, parse_constant=lambda _: None)
            if not isinstance(payload, dict) or payload.get("errors"):
                return None
            root = payload["data"]["variant" if variant_id else "product"]
            if not isinstance(root, dict) or ("id" in root and _identifier(root["id"]) != (variant_id or product_id)):
                raise MarketHistoryError("StockX returned a different product or variant.")
            return root["market"]
        except (ValueError, KeyError, TypeError):
            raise MarketHistoryError("StockX returned an unreadable seller-market response.") from None

    @staticmethod
    def _summary(market):
        if market is None:
            return None
        try:
            cards = market["statistics"]["cards"]
            by_type = {card["cardType"]: card["primaryData"]["context"] for card in cards}
            price = by_type.get("PERIOD_STATS")
            count = by_type.get("SALES_COUNT")
            if price is not None and (price.get("currency") != "CAD" or price.get("format") != "currency"):
                raise ValueError
            amount = money(price["value"]) if price and price.get("value") is not None else None
            number = count.get("value") if count else None
            if number is not None and (not isinstance(number, str) or not number.isascii() or not number.isdigit()):
                raise ValueError
            return MarketSummary(int(number) if number is not None else None, amount)
        except (KeyError, TypeError, ValueError):
            raise MarketHistoryError("StockX returned an invalid seller summary.") from None

    @staticmethod
    def _snapshot(raw, market, product_id, variant_id, size, summary, image):
        try:
            fetched_at = timestamp(raw["fetched_at"])
            edges = market["sales"]["edges"]
            if not isinstance(edges, list) or len(edges) > 50:
                raise ValueError
            sales = []
            for edge in edges:
                node = edge["node"]
                variant = node["associatedVariant"]
                # Product-scoped responses identify the product at their root;
                # variant-scoped responses also include it on each sale.
                parent = variant.get("product")
                if (variant_id is not None and not isinstance(parent, dict)
                        or parent is not None and _identifier(parent["id"]) != product_id):
                    raise ValueError
                sales.append(MarketSale(None, product_id, _identifier(variant["id"]), timestamp(node["createdAt"]),
                    money(node["amount"]), "CAD", variant["sizeChart"]["baseSize"]))
            start = min((sale.sold_at for sale in sales), default=fetched_at - timedelta(microseconds=1))
            return MarketSnapshot(product_id, "CAD", start, fetched_at, fetched_at, False, tuple(sales),
                                  variant_id, size, image, "SELLER", summary)
        except (KeyError, TypeError, ValueError):
            raise MarketHistoryError("StockX returned invalid or incomplete sale records.") from None

    def close(self):
        with self.lock:
            self.browser.close()


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError
    return result


def money(value):
    if type(value) not in {str, int, Decimal}:
        raise MarketHistoryError("A sale price is missing or unreadable.")
    try:
        amount = Decimal(value)
        if not amount.is_finite() or amount <= 0 or amount.as_tuple().exponent < -2:
            raise ValueError
        return amount
    except (InvalidOperation, ValueError):
        raise MarketHistoryError("A sale price is missing or unreadable.") from None
