"""Read-only presenters for the existing Brand and LAUNCH scrapers.

These adapters expose the source fields to the phone app without invoking the
existing StockX profitability runners. A Brand listing price is not a purchase
cost or expected payout, and an unavailable value remains ``None``.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re
from typing import Callable, Iterable

from services import brand_catalogue
from services.launch import TARGET_SIZES
from services.launch.brand import fetch_launch_products
from services.launch.models import LaunchCandidate
from mobile_app.launch_budget import rank_launch_result
from utils.size_normalization import normalize_size


SOURCE_LAUNCH = "launch"
SOURCE_BRAND_CATALOGUE = "brand_catalogue"
_PRICE_RE = re.compile(r"(?:CAD\s*)?\$\s*([\d,]+(?:\.\d{1,2})?)", re.I)


def _decimal_price(value: object, *, currency: str | None = "CAD") -> Decimal | None:
    """Parse CAD money without passing through binary floating point."""

    if currency and currency.upper() != "CAD":
        return None
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        amount = value
    else:
        raw = str(value).strip()
        match = _PRICE_RE.search(raw)
        if match:
            raw = match.group(1).replace(",", "")
        elif not re.fullmatch(r"\d+(?:\.\d{1,2})?", raw):
            return None
        try:
            amount = Decimal(raw)
        except InvalidOperation:
            return None
    return amount if amount.is_finite() and amount >= 0 else None


def _money_string(value: object) -> str | None:
    """Serialize an existing money result through Decimal, never float math."""

    amount = _decimal_price(value)
    return format(amount.quantize(Decimal("0.01")), "f") if amount is not None else None


def _ratio_string(value: object) -> str | None:
    if value is None:
        return None
    try:
        ratio = Decimal(str(value))
    except InvalidOperation:
        return None
    return format(ratio, "f") if ratio.is_finite() else None


def _category(name: str, source_category: str | None = None) -> str:
    if source_category in {"footwear", "apparel"}:
        return source_category
    return brand_catalogue.classify_product_category(name)


def _launch_row(product) -> dict:
    name = " ".join(part.strip() for part in (product.title, product.subtitle) if part and part.strip())
    return {
        "source": SOURCE_LAUNCH,
        "name": name or "Unknown Brand product",
        "style_codes": [product.style_code] if product.style_code else [],
        "listed_price_cad": _decimal_price(product.price, currency=product.currency),
        "url": product.url or None,
        "image_url": product.image_url or None,
        "category": _category(name, product.product_type),
        "change_type": None,
        "available_sizes": list(product.available_sizes),
        "checkout_price_cad": _decimal_price(product.real_price, currency=product.currency),
    }


def _catalogue_row(product: dict) -> dict:
    name = str(product.get("product") or "Unknown Brand product").strip()
    styles = [str(code).strip().upper() for code in product.get("style_codes", []) if str(code).strip()]
    return {
        "source": SOURCE_BRAND_CATALOGUE,
        "name": name,
        "style_codes": list(dict.fromkeys(styles)),
        "listed_price_cad": _decimal_price(product.get("price")),
        "url": str(product.get("link") or "").strip() or None,
        "image_url": str(product.get("image_url") or "").strip() or None,
        "category": _category(name, product.get("category")),
        "change_type": None,
    }


def _launch_candidate_row(candidate) -> dict:
    product = candidate.product
    size_check = candidate.size_check
    row = _launch_row(product)
    payout = (
        size_check.net_sales
        if size_check.profit_source == "avg sale"
        else size_check.net_highest_bid
        if size_check.profit_source == "highest bid"
        else None
    )
    row.update(
        {
            "product_id": product.product_id,
            "size": size_check.size,
            "seller_payout_cad": _money_string(payout),
            "profit_cad": _money_string(size_check.profit),
            "roi": _ratio_string(candidate.roi),
            "stockx_url": None,
            "highlight": bool(size_check.worth_highlighting),
            "highlight_reason": size_check.profit_source,
            "market_average_cad": _money_string(size_check.avg_sales),
            "market_highest_bid_cad": _money_string(size_check.highest_bid),
        }
    )
    return row


def present_launch_results(checks, *, budget: object | None = None, profitable_only: bool = True) -> dict:
    """Present existing LAUNCH checks using exact CAD filter/ranking boundaries.

    ``checks`` must already contain market results. This function performs no
    network calls; optional budget ranking preserves the legacy ROI/knapsack
    behavior with Decimal amounts rather than the older float calculations.
    """

    candidates = []
    for check in checks:
        eligible = [size for size in check.size_checks
                    if _decimal_price(size.profit) is not None
                    and (not profitable_only or size.worth_highlighting)]
        if eligible:
            size = max(eligible, key=lambda item: _decimal_price(item.profit))
            candidates.append(LaunchCandidate(check.product, size, None))
    return rank_launch_result({
        "source": SOURCE_LAUNCH,
        "candidates": [_launch_candidate_row(candidate) for candidate in candidates],
    }, budget)


def scan_launch_bids(catalog, live_prices, *, fetcher=None) -> dict:
    """Rank in-stock LAUNCH sizes using current CAD bids and configured cost estimates."""
    from mobile_app.catalog import CatalogError
    from mobile_app.launch_budget import MAX_CANDIDATES
    from services.repricer_fees import cents, payout_for_ask
    from services.launch.pricing import DISCOUNT_RATE, TAX_RATE
    from services.stockx_selling import StockxReadError

    products = (fetcher or fetch_launch_products)(target_sizes=TARGET_SIZES)
    candidates = []
    excluded = 0
    read_prices = False
    market_errors = (CatalogError, StockxReadError, ValueError)
    for product in products:
        row = _launch_row(product)
        listed = row["listed_price_cad"]
        if not product.style_code or not listed or not row["available_sizes"]:
            excluded += 1
            continue
        cost = cents(listed * Decimal(str(DISCOUNT_RATE)) * Decimal(str(TAX_RATE)))
        if cost <= 0:
            excluded += 1
            continue
        try:
            match = catalog.search(product.style_code)
            if match["status"] != "matched":
                excluded += 1
                continue
            identity = match["product"]
            variants = catalog.catalog_sizes(identity)["sizes"]
        except market_errors:
            excluded += 1
            continue

        by_size = {}
        for variant in variants:
            by_size.setdefault(normalize_size(variant["size"]), []).append(variant["variant_id"])
        for brand_size in dict.fromkeys(row["available_sizes"]):
            exact = by_size.get(normalize_size(brand_size), ())
            if len(exact) != 1:
                excluded += 1
                continue
            try:
                quote = live_prices.read(identity["product_id"], exact[0])
            except market_errors:
                excluded += 1
                continue
            if quote.get("currency") != "CAD":
                excluded += 1
                continue
            read_prices = True
            bid = _decimal_price(quote.get("highest_bid"))
            payout = payout_for_ask(bid, "STANDARD")
            if payout is not None and payout > cost:
                candidates.append({**row, "product_id": identity["product_id"], "size": brand_size,
                                   "checkout_price_cad": cost, "seller_payout_cad": payout,
                                   "profit_cad": payout - cost, "market_highest_bid_cad": bid,
                                   "stockx_url": identity.get("stockx_url"), "highlight_reason": "highest bid"})
    if len(candidates) > MAX_CANDIDATES:
        raise ValueError("Too many profitable LAUNCH sizes to rank.")
    return rank_launch_result({"source": SOURCE_LAUNCH, "candidates": candidates,
                              "profitability_available": read_prices or not products, "excluded_count": excluded})


def present_brand_catalogue_scan(scan) -> dict:
    """Present an already-computed BrandCatalogueScan without fetching market data."""

    result = scan.result
    candidates = []
    for candidate in result.candidates:
        source_product = next(
            (row for row in scan.products if row.get("link") == candidate.link),
            {},
        )
        candidates.append(
            {
                "source": SOURCE_BRAND_CATALOGUE,
                "name": candidate.product,
                "style_codes": [candidate.style_code] if candidate.style_code else [],
                "listed_price_cad": _money_string(candidate.listed_price),
                "checkout_price_cad": _money_string(candidate.discounted_price),
                "url": candidate.link or None,
                "image_url": str(source_product.get("image_url") or "").strip() or None,
                "category": _category(
                    str(source_product.get("product") or candidate.product),
                    source_product.get("category"),
                ),
                "change_type": None,
                "size": candidate.best_size,
                "seller_payout_cad": _money_string(
                    candidate.net_avg_sale
                    if candidate.profit_source == "avg sale"
                    else candidate.net_highest_bid
                    if candidate.profit_source == "highest bid"
                    else None
                ),
                "profit_cad": _money_string(candidate.estimated_profit),
                "roi": _ratio_string(
                    (Decimal(str(candidate.estimated_profit)) / Decimal(str(candidate.discounted_price)))
                    if candidate.discounted_price else None
                ),
                "stockx_url": candidate.stockx_link or None,
                "highlight": True,
                "highlight_reason": candidate.profit_source,
                "market_average_cad": _money_string(candidate.avg_sale),
                "market_highest_bid_cad": _money_string(candidate.highest_bid),
            }
        )
    return {
        "source": SOURCE_BRAND_CATALOGUE,
        "category_filter": scan.category,
        "candidates": candidates,
        "scanned_style_codes": result.scanned_style_codes,
        "skipped_missing_price": result.skipped_missing_price,
        "unresolved_style_codes": list(result.unresolved_style_codes),
        "stockx_error_style_codes": list(result.stockx_error_style_codes),
    }


def scan_brand_sources(
    source: str,
    *,
    category: str | None = None,
    target_sizes: Iterable[str] | None = None,
    launch_fetcher: Callable | None = None,
    catalogue_fetcher: Callable | None = None,
) -> list[dict]:
    """Fetch and normalize one existing Brand source for a phone initiated scan.

    ``launch`` uses the existing in-stock index, detail parser, and target-size
    availability filter. ``brand_catalogue`` retains the existing footwear /
    apparel category filter. Neither path performs a StockX request or write.
    Fetchers are injectable for tests and controlled app orchestration.
    """

    if source == SOURCE_LAUNCH:
        sizes = set(target_sizes if target_sizes is not None else TARGET_SIZES)
        products = (launch_fetcher or fetch_launch_products)(target_sizes=sizes)
        return [_launch_row(product) for product in products]
    if source == SOURCE_BRAND_CATALOGUE:
        normalized = brand_catalogue.normalize_category(category)
        products = (catalogue_fetcher or brand_catalogue.fetch_brand_catalogue_products)(normalized)
        return [
            _catalogue_row(product)
            for product in products
            if product.get("category") in {"footwear", "apparel"}
            and (normalized is None or product.get("category") == normalized)
        ]
    raise ValueError("Source must be `launch` or `brand_catalogue`.")
