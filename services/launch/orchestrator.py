"""High-level LAUNCH scraper entry points."""

from .config import TARGET_SIZES
from .market import check_launch_products
from .brand import fetch_launch_products
from .ranking import build_launch_candidates


def scrape_launch(target_sizes=TARGET_SIZES):
    """Layer 1: Brand availability first, StockX profitability second."""

    products = fetch_launch_products(target_sizes=target_sizes)
    return check_launch_products(products)


def scrape_launch_candidates(target_sizes=TARGET_SIZES, profitable_only=True):
    """Layer 1 + 2: scrape market checks, then build one candidate per product."""

    checks = scrape_launch(target_sizes=target_sizes)
    return build_launch_candidates(checks, profitable_only=profitable_only)
