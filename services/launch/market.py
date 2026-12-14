"""StockX market-data enrichment and per-size profit checks."""

from concurrent.futures import ThreadPoolExecutor, as_completed
import time

from services.stockx import get_productId, get_product_market_data

from .config import (
    MIN_PROFIT_CAD,
    STOCKX_NET_RATE,
    STOCKX_RETRIES,
    STOCKX_RETRY_DELAY_SECONDS,
    STOCKX_WORKERS,
)
from .models import LaunchCheck, LaunchSizeMarket
from .utils import to_float


def check_launch_products(products, stockx_workers=STOCKX_WORKERS):
    """Attach StockX market data and profitability result to each Brand product."""

    products = [product for product in products if product.style_code]
    # StockX is queried once per unique style code, then reused for every Brand
    # product/size with that style code.
    market_by_style = fetch_market_data_for_styles(
        {product.style_code for product in products},
        max_workers=stockx_workers,
    )

    return [
        evaluate_product(product, market_by_style.get(product.style_code))
        for product in products
    ]


def fetch_market_data_for_styles(style_codes, max_workers=STOCKX_WORKERS):
    """Fetch StockX data once per unique Brand style code."""

    style_codes = sorted(code for code in style_codes if code)
    if not style_codes:
        return {}

    market_by_style = {}
    worker_count = min(max_workers, len(style_codes))
    # Threads improve total runtime, but StockX HTTP calls are still throttled
    # inside services.stockx.stockx_get to avoid 429 bursts.
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = {
            pool.submit(fetch_market_data_for_style, style_code): style_code
            for style_code in style_codes
        }
        for future in as_completed(futures):
            style_code = futures[future]
            try:
                market_by_style[style_code] = future.result()
            except Exception as exc:
                print(f"StockX lookup failed for {style_code}: {exc}")
                market_by_style[style_code] = None

    return market_by_style


def fetch_market_data_for_style(style_code):
    """Resolve StockX product ID, then fetch all variant market data at once."""

    last_error = None
    for attempt in range(1, STOCKX_RETRIES + 2):
        try:
            product_id = get_productId(style_code)
            if product_id:
                market_data = get_product_market_data(product_id)
                if market_data:
                    return market_data
        except Exception as exc:
            last_error = exc

        if attempt <= STOCKX_RETRIES:
            # Backoff matters because retrying too quickly after a 429 often
            # just creates another 429.
            time.sleep(STOCKX_RETRY_DELAY_SECONDS * attempt)

    if last_error:
        raise last_error
    return None


def evaluate_product(product, market_data):
    """Pick the best available size and decide whether the spread is worth it."""

    best_size = None
    best_sale = None
    best_net_sale = None
    best_bid = None
    best_net_bid = None
    best_profit_source = None
    best_profit = None
    size_checks = []

    for size in product.available_sizes:
        market = market_for_size(market_data, size)
        sale = to_float((market or {}).get("avg_sales"))

        # StockX avg_sales is gross. net_sale estimates seller proceeds after
        # the current fee assumption, so profit uses net sale, not gross.
        net_sale = calculate_net_sale(sale)
        highest_bid = to_float((market or {}).get("highest_bid"))
        net_highest_bid = calculate_net_sale(highest_bid)
        avg_sale_profit = (
            round(net_sale - product.real_price, 2)
            if net_sale is not None and product.real_price is not None
            else None
        )
        highest_bid_profit = (
            round(net_highest_bid - product.real_price, 2)
            if net_highest_bid is not None and product.real_price is not None
            else None
        )
        profit, profit_source = best_profit_result(
            avg_sale_profit,
            highest_bid_profit,
        )
        net_sales_above_real_price = bool(
            net_sale is not None
            and product.real_price is not None
            and net_sale > product.real_price
        )
        net_highest_bid_above_real_price = bool(
            net_highest_bid is not None
            and product.real_price is not None
            and net_highest_bid > product.real_price
        )
        # worth_highlighting is intentionally broader than worth_buying: the
        # legacy command uses it to show products where any size passes either
        # quick profitability signal.
        size_checks.append(
            LaunchSizeMarket(
                size=size,
                market_data=market,
                avg_sales=sale,
                net_sales=net_sale,
                highest_bid=highest_bid,
                net_highest_bid=net_highest_bid,
                avg_sale_profit=avg_sale_profit,
                highest_bid_profit=highest_bid_profit,
                profit=profit,
                profit_source=profit_source,
                net_sales_above_real_price=net_sales_above_real_price,
                net_highest_bid_above_real_price=net_highest_bid_above_real_price,
                worth_highlighting=(
                    net_sales_above_real_price or net_highest_bid_above_real_price
                ),
            )
        )

        if profit is not None and (best_profit is None or profit > best_profit):
            best_size = size
            best_sale = sale
            best_net_sale = net_sale
            best_bid = highest_bid
            best_net_bid = net_highest_bid
            best_profit_source = profit_source
            best_profit = profit

    estimated_profit = best_profit
    worth_buying = bool(
        estimated_profit is not None
        and estimated_profit >= MIN_PROFIT_CAD
    )

    return LaunchCheck(
        product=product,
        market_data=market_data,
        size_checks=size_checks,
        best_size=best_size,
        best_sale=best_sale,
        best_net_sale=best_net_sale,
        best_bid=best_bid,
        best_net_bid=best_net_bid,
        best_profit_source=best_profit_source,
        estimated_profit=estimated_profit,
        worth_buying=worth_buying,
    )


def market_for_size(market_data, size):
    """Normalize a few common StockX size key formats."""

    if not market_data:
        return None

    candidates = (size, f"M {size}", f"{size}M", f"{size}.0")
    for candidate in candidates:
        if candidate in market_data:
            return market_data[candidate]
    return None


def calculate_net_sale(avg_sale):
    """Estimate StockX seller proceeds after fees from gross average sale."""

    if avg_sale is None:
        return None
    return round(avg_sale * STOCKX_NET_RATE, 2)


def best_profit_result(avg_sale_profit, highest_bid_profit):
    """Return the better profit value and whether it came from avg sale or bid."""

    candidates = [
        ("avg sale", avg_sale_profit),
        ("highest bid", highest_bid_profit),
    ]
    candidates = [(source, profit) for source, profit in candidates if profit is not None]
    if not candidates:
        return None, None

    source, profit = max(candidates, key=lambda item: item[1])
    return profit, source
