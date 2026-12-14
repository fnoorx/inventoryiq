"""The bot's exact style/size search, using read-only phone transports."""

from decimal import Decimal
import re
import threading
import time

import requests

from mobile_app.catalog import CatalogError, ID, catalog_env_path, preview_headers, text
from services.stockx_market_history import MarketHistoryError, _identifier, get_product_market_data
from services.stockx_selling import StockxReadError
from utils.size_normalization import normalize_size
from utils.stockx_identity import market_style_codes_match, split_market_style_codes


class StockxStyleCatalog:
    """Bounded catalog GETs only; reread changed credentials, never refresh them."""

    def __init__(self, *, get=requests.get, headers_fn=preview_headers):
        self.get = get
        self.headers_fn = headers_fn
        self.lock = threading.Lock()
        self.next_request = 0

    def read_json(self, path, params=None, *, deadline=None):
        search = path == "/catalog/search"
        if search:
            if (not isinstance(params, dict) or set(params) != {"query", "pageNumber", "pageSize"}
                    or not isinstance(params["query"], str) or not 1 <= len(params["query"]) <= 200
                    or params["pageNumber"] != 1 or params["pageSize"] != 5):
                raise CatalogError("Invalid exact-style catalog search.", 400)
        elif params is not None or not re.fullmatch(rf"/catalog/products/{ID}(?:/variants)?", path):
            raise CatalogError("Invalid catalog identifier.", 400)
        with self.lock:
            headers = self.headers_fn(catalog_env_path())
            for attempt in range(2):
                delay = self.next_request - time.monotonic()
                if delay > 0:
                    if deadline is not None and time.monotonic() + delay + 1 >= deadline:
                        raise CatalogError("Catalog search exceeded the request time limit. Retry shortly.", 502)
                    time.sleep(delay)
                self.next_request = time.monotonic() + 1
                timeout = (3, 6)
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 2:
                        raise CatalogError("Catalog search exceeded the request time limit. Retry shortly.", 502)
                    timeout = (min(3, remaining / 3), min(6, remaining / 2))
                try:
                    response = self.get("https://api.stockx.com/v2" + path, params=params,
                                        headers=headers, timeout=timeout, allow_redirects=False)
                except requests.RequestException:
                    raise CatalogError("StockX could not be reached. Retry the lookup.", 502) from None
                if response.status_code == 401 and attempt == 0:
                    current = self.headers_fn(catalog_env_path())
                    if current.get("Authorization") != headers.get("Authorization"):
                        headers = current
                        continue
                if response.status_code in {401, 403}:
                    raise CatalogError("StockX authorization is unavailable or expired on this computer.")
                if response.status_code == 404:
                    return None
                if response.status_code == 429:
                    raise CatalogError("StockX is limiting requests. Wait a moment and retry.", 429)
                if response.status_code != 200:
                    raise CatalogError("StockX returned a temporary catalog error. Retry the lookup.", 502)
                try:
                    result = response.json(parse_float=Decimal)
                except ValueError:
                    raise CatalogError("StockX returned an unreadable catalog reply.", 502) from None
                if not isinstance(result, (dict, list)):
                    raise CatalogError("StockX returned an unexpected catalog reply.", 502)
                return result


class StockxStyleMarketSearch:
    def __init__(self, *, read_json=None, seller_market=None, inventory_lookup=None, live_prices=None):
        self.read_json = read_json or StockxStyleCatalog().read_json
        self.seller_market = seller_market
        self.inventory_lookup = inventory_lookup
        self.live_prices = live_prices

    def catalog_sizes(self, product, *, deadline=None):
        """Read the variants of the already verified catalog product."""
        product_id = _identifier(product["product_id"])
        path = f"/catalog/products/{product_id}/variants"
        if isinstance(getattr(self.read_json, "__self__", None), StockxStyleCatalog):
            result = self.read_json(path, deadline=deadline)
        else:
            result = self.read_json(path)
        variants = result.get("variants") if isinstance(result, dict) else result
        if not isinstance(variants, list) or len(variants) > 250:
            raise CatalogError("Catalog sizes are unavailable.", 503)
        by_size = {}
        for variant in variants:
            if not isinstance(variant, dict) or not re.fullmatch(ID, text(variant.get("variantId"))):
                continue
            if "productId" in variant and text(variant["productId"]).lower() != product_id:
                raise CatalogError("StockX returned sizes for a different product.", 503)
            size = text(variant.get("variantValue"))
            if not size or len(size) > 80:
                continue
            chart = variant.get("sizeChart")
            default = chart.get("defaultConversion") if isinstance(chart, dict) else None
            variant_id = _identifier(variant["variantId"])
            by_size.setdefault(size.casefold(), {})[variant_id] = {
                "variant_id": variant_id, "size": size,
                "size_system": text(default.get("type")) if isinstance(default, dict) else "",
            }
        return {"product_id": product_id, "sizes": [
            next(iter(matches.values())) for matches in by_size.values() if len(matches) == 1
        ]}

    def search(self, identifier, size=None, *, deadline=None, catalog_view=None):
        def read(path, params=None):
            owner = getattr(self.read_json, "__self__", None)
            if deadline is not None and isinstance(owner, StockxStyleCatalog):
                return self.read_json(path, params, deadline=deadline)
            return self.read_json(path, params)
        if (not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 200
                or size is not None and (not isinstance(size, str) or not size.strip() or len(size) > 80)):
            raise ValueError("Enter a style code or inventory ID and an optional size.")
        style = identifier.strip().upper()
        inventory_id = None
        stored_product_id = None
        if style.startswith("INV-"):
            match = re.fullmatch(r"INV-(\d{6}|[1-9]\d{6,})", style)
            if not match or int(match.group(1)) <= 0:
                raise ValueError("Inventory IDs must use the format INV-000001.")
            if size:
                raise ValueError("Do not provide a size with an inventory ID; the stored unit size is used automatically.")
            if self.inventory_lookup is None:
                raise ValueError("Inventory ID lookup is not configured for this inventory source.")
            unit = self.inventory_lookup(style)
            if unit is None:
                raise ValueError(f"Inventory item {style} was not found.")
            value = unit.get if isinstance(unit, dict) else lambda name: getattr(unit, name, None)
            if value("inventory_id") != style:
                raise ValueError("The inventory source returned a different inventory ID.")
            inventory_id = style
            style, size = text(value("style_code")), text(value("size"))
            stored_product_id = value("stockx_product_id") or None
            if not style or not size:
                raise ValueError(f"Inventory item {inventory_id} has no stored style code or size.")
        product_id = _identifier(stored_product_id) if stored_product_id else None
        if product_id is None and split_market_style_codes(style):
            response = read("/catalog/search", {"query": style, "pageNumber": 1, "pageSize": 5})
            if response is not None and (not isinstance(response, dict) or not isinstance(response.get("products"), list)):
                raise CatalogError("StockX returned an unreadable product search.", 502)
            matches = dict.fromkeys(
                _identifier(candidate.get("productId")) for candidate in (response or {}).get("products", [])
                if isinstance(candidate, dict) and market_style_codes_match(style, candidate.get("styleId"))
            )
            if len(matches) > 1:
                return {"status": "ambiguous", "message": f"StockX returned multiple products for {style}."}
            product_id = next(iter(matches), None)
        missing = {"status": "not_found", "message": f"No exact StockX product or size was found for {style}.",
                   "inventory_id": inventory_id, "product": None, "market": None}
        if product_id is None:
            return missing
        details = read(f"/catalog/products/{product_id}")
        if details is None:
            return missing
        if (not isinstance(details, dict) or details.get("productId") is not None
                and _identifier(details["productId"]) != product_id):
            raise CatalogError("StockX returned conflicting product identifiers.", 502)
        if not market_style_codes_match(style, details.get("styleId")) or not text(details.get("title")):
            return missing
        variant_id, raw_size = None, None
        if size is not None:
            variants = read(f"/catalog/products/{product_id}/variants")
            variants = variants.get("variants") if isinstance(variants, dict) else variants
            if not isinstance(variants, list):
                return missing
            matches = [variant for variant in variants if isinstance(variant, dict)
                       and normalize_size(variant.get("variantValue")) == normalize_size(size)]
            if len(matches) != 1:
                return missing
            # Revalidate stored variants by size rather than trusting a stale ID.
            variant_id = _identifier(matches[0].get("variantId"))
            raw_size = text(matches[0].get("variantValue"))
        slug = text(details.get("urlKey"))
        stockx_url = "https://stockx.com/" + slug if re.fullmatch(r"[a-z0-9][a-z0-9-]{1,200}", slug) else None
        product = {"product_id": product_id, "variant_id": variant_id, "title": text(details.get("title")),
                   "style_code": text(details.get("styleId")).upper(), "variant_value": raw_size,
                   "stockx_url": stockx_url}
        if catalog_view in ("product", "catalog"):
            product["product_type"] = text(details.get("productType"))
        if catalog_view == "product":
            return {"status": "matched", "product": product}
        if catalog_view == "catalog":
            try:
                sizes = self.catalog_sizes(product, deadline=deadline)["sizes"]
            except CatalogError:
                sizes = None
            return {"status": "matched", "product": product, "sizes": sizes}
        market = get_product_market_data(product_id, raw_size, timezone="America/Toronto")
        if self.seller_market is None:
            market["message"] = "Recent sales need the StockX browser connection on your PC."
        if self.seller_market is not None:
            try:
                if deadline is not None:
                    market = self.seller_market.lookup(product, "size" if size is not None else "product", deadline=deadline)
                else:
                    market = self.seller_market.lookup(product, "size" if size is not None else "product")
            except MarketHistoryError:
                market["message"] = "Seller View market data is temporarily unavailable. Retry shortly."
        result = {"status": "matched", "message": "Exact StockX product match.",
                  "inventory_id": inventory_id, "product": product, "market": market}
        if self.live_prices is not None and variant_id is not None:
            result["live_prices"] = None
            try:
                if deadline is None or time.monotonic() + 10 < deadline:
                    result["live_prices"] = self.live_prices.read(product_id, variant_id)
            except (CatalogError, StockxReadError, ValueError):
                pass
        return result
