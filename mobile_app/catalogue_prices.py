"""Read gross StockX prices for one exact FEED style; never estimate proceeds."""

from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from mobile_app.catalog import ID, text
from utils.stockx_identity import market_style_codes_match


MAX_VARIANTS = 100
CENT = Decimal("0.01")


def estimate_from_ask(ask, listed_price, discount_percent):
    """Estimate net and profit using the owner's 8% + 3% assumption.

    FEED's listed price is not an actual checkout cost: profit is before
    purchase tax and any other deductions. Missing or invalid amounts stay null.
    """
    def amount(value):
        if not isinstance(value, str) or not re.fullmatch(r"\d{1,8}(?:\.\d{1,2})?", value):
            return None
        try:
            parsed = Decimal(value)
            return parsed if parsed.is_finite() and parsed >= 0 else None
        except InvalidOperation:
            return None
    ask_value, cost, discount = amount(ask), amount(listed_price), amount(discount_percent)
    if discount is None or discount >= 100:
        raise ValueError("Use a discount from 0 to below 100 percent.")
    discounted = ((cost * (Decimal("1") - discount / 100)).quantize(CENT, rounding=ROUND_HALF_UP)
                  if cost is not None else None)
    net = (ask_value * Decimal("0.89")).quantize(CENT, rounding=ROUND_HALF_UP) if ask_value is not None else None
    return {"discounted_list_price": format(discounted, ".2f") if discounted is not None else None,
            "estimated_payout": format(net, ".2f") if net is not None else None,
            "estimated_profit": format(net - discounted, ".2f") if net is not None and discounted is not None else None,
            "assumption": "8% seller fee + 3% transaction fee; before purchase tax and other deductions"}


def read_style_prices(style_code, *, read_json, prices, listed_price=None, discount_percent="0",
                      offset=0, limit=4, expected_variants_id=None):
    """Return each validated variant, retaining failures as unavailable.

    The caller controls batching, deadlines and snapshot identity. This helper
    uses only catalog and market-data reads; no fee or payout is inferred.
    """
    if not isinstance(style_code, str) or not style_code.strip() or len(style_code) > 80:
        raise ValueError("Use an exact saved style code.")
    style_code = style_code.strip().upper()
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 4:
        raise ValueError("Use a bounded size page.")
    # Validate the discount even if no product or market data is found.
    estimate_from_ask(None, listed_price, discount_percent)
    search = read_json("/catalog/search", {"query": style_code, "pageNumber": 1, "pageSize": 5})
    if not isinstance(search, dict) or not isinstance(search.get("products"), list):
        raise ValueError("StockX catalog search is unavailable.")
    if search.get("hasNextPage") is True:
        return {"status": "unavailable", "variants": [], "reason": "Product search has more results; exact match is uncertain."}
    matches = [row for row in search["products"] if isinstance(row, dict)
               and market_style_codes_match(style_code, row.get("styleId"))
               and isinstance(row.get("productId"), str) and re.fullmatch(ID, row["productId"])]
    if len(matches) != 1:
        return {"status": "unavailable", "variants": [], "reason": "No unique exact product match."}
    product_id = matches[0]["productId"]
    detail = read_json(f"/catalog/products/{product_id}")
    if (not isinstance(detail, dict) or detail.get("productId") != product_id
            or not market_style_codes_match(style_code, detail.get("styleId")) or not text(detail.get("title"))):
        return {"status": "unavailable", "variants": [], "reason": "Product identity could not be verified."}
    response = read_json(f"/catalog/products/{product_id}/variants")
    if isinstance(response, dict) and response.get("hasNextPage") is True:
        return {"status": "unavailable", "variants": [], "reason": "Size list is incomplete."}
    variants = response.get("variants") if isinstance(response, dict) else response
    if not isinstance(variants, list) or not variants or len(variants) > MAX_VARIANTS:
        return {"status": "unavailable", "variants": [], "reason": "Size list unavailable or too large."}
    ids = [v.get("variantId") for v in variants if isinstance(v, dict)]
    if (len(ids) != len(variants)
            or any(not isinstance(v, str) or not re.fullmatch(ID, v) for v in ids)
            or len(set(ids)) != len(ids)
            or any(not text(v.get("variantValue")) for v in variants)):
        return {"status": "unavailable", "variants": [], "reason": "Size identities could not be verified."}
    variants_id = hashlib.sha256(json.dumps(
        [[item["variantId"], text(item["variantValue"])] for item in variants],
        ensure_ascii=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    if expected_variants_id is not None and expected_variants_id != variants_id:
        return {"status": "unavailable", "variants": [], "reason": "Size list changed during this check."}
    if offset >= len(variants):
        raise ValueError("Size page is beyond the catalog response.")
    results = []
    for variant in variants[offset:offset + limit]:
        row = {"size": text(variant["variantValue"]), "lowest_ask": None, "highest_bid": None,
               "flex_lowest_ask": None, "beat_us": None, "status": "unavailable"}
        try:
            quote = prices.read(product_id, variant["variantId"])
            if not isinstance(quote, dict) or quote.get("currency") != "CAD":
                raise ValueError
            row.update({key: quote.get(key) for key in ("lowest_ask", "highest_bid", "flex_lowest_ask", "beat_us")})
            row["status"] = "available"
        except Exception:
            pass
        row.update(estimate_from_ask(row["lowest_ask"], listed_price, discount_percent))
        results.append(row)
    return {"status": "complete" if all(row["status"] == "available" for row in results) else "partial",
            "product": text(detail["title"]), "variants": results,
            "variants_id": variants_id,
            "total_variants": len(variants), "next_offset": offset + len(results) if offset + len(results) < len(variants) else None,
            "seller_history": None, "seller_payout": None, "profit": None}
