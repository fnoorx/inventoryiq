"""One-shot, read-only Seller View check for an isolated ECS test task.

Pass a catalog-verified product URL and IDs as non-secret environment values.
This starts no bot, opens no database, and logs no provider response bodies.
"""

from __future__ import annotations

import os
import shutil
import subprocess

from mobile_app.market import StockxSellerMarket
from mobile_app.stockx_chromium import ChromiumStockxBrowser, create_driver
from services.stockx_market_history import MarketHistoryError


def create_display_driver():
    """Use standard Chromium with the test task's virtual display."""
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service

    chromium = shutil.which("chromium")
    chromedriver = shutil.which("chromedriver")
    if not chromium or not chromedriver or not os.environ.get("DISPLAY"):
        raise MarketHistoryError("The display browser is unavailable.")
    options = webdriver.ChromeOptions()
    options.binary_location = chromium
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--no-sandbox")
    options.add_argument("--window-size=1280,900")
    options.page_load_strategy = "eager"
    return webdriver.Chrome(options=options, service=Service(
        executable_path=chromedriver, log_output=subprocess.DEVNULL))


def diagnose_page(url: str, product_id: str, driver_factory) -> None:
    """Log only proof flags; never log page bodies, cookies or request headers."""
    driver = None
    stage = "browser startup"
    try:
        driver = driver_factory()
        driver.set_page_load_timeout(20)
        stage = "page navigation"
        driver.get(url)
        stage = "page identity"
        proof = driver.execute_script("""
            const scripts = Array.from(document.querySelectorAll('script[type="application/ld+json"]'));
            let matched = false;
            for (const script of scripts) {
                try {
                    const value = JSON.parse(script.textContent);
                    const nodes = Array.isArray(value) ? value : [value];
                    matched ||= nodes.some(node => node && node['@type'] === 'Product' && node.sku === arguments[0]);
                } catch (_) {}
            }
            return {scriptCount: scripts.length, skuMatched: matched, titleIsError: document.title === 'Error'};
        """, product_id)
        print("Seller View page proof: "
              f"exact_url={driver.current_url == url}, "
              f"json_ld_count={proof['scriptCount']}, "
              f"matched_sku={proof['skuMatched']}, "
              f"error_title={proof['titleIsError']}.")
    except Exception as exc:
        print(f"Seller View page proof: {stage} failed ({type(exc).__name__}).")
    finally:
        if driver is not None:
            driver.quit()


def main() -> int:
    product = {
        "product_id": os.environ.get("SMOKE_PRODUCT_ID"),
        "variant_id": os.environ.get("SMOKE_VARIANT_ID"),
        "stockx_url": os.environ.get("SMOKE_STOCKX_URL"),
        "variant_value": os.environ.get("SMOKE_VARIANT_VALUE"),
    }
    if not all(product.values()):
        print("Seller View smoke: required catalog identity is missing.")
        return 2

    driver_factory = create_display_driver if os.environ.get("SMOKE_DISPLAY") == "1" else create_driver
    market = StockxSellerMarket(ChromiumStockxBrowser(driver_factory=driver_factory))
    for scope in ("product", "size"):
        try:
            report = market.lookup(product, scope)
        except MarketHistoryError as exc:
            print(f"Seller View smoke {scope}: unavailable ({exc}).")
            diagnose_page(product["stockx_url"], product["product_id"], driver_factory)
            return 1
        expected_variant = product["variant_id"] if scope == "size" else None
        if (report.get("viewer_context") != "SELLER" or report.get("currency") != "CAD"
                or report.get("market") != "CA" or report.get("product_id") != product["product_id"]
                or report.get("variant_id") != expected_variant
                or not report.get("image_url") or report.get("observed_sales_count", 0) < 1):
            print(f"Seller View smoke {scope}: verified image or sales history is missing.")
            return 1
        print(f"Seller View smoke {scope}: verified image and "
              f"{report['observed_sales_count']} observed seller sales.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
