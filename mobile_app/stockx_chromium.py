"""Read-only Seller View transport for the image's installed Chromium.

The browser has its own temporary profile. No StockX API tokens, saved browser
profiles, cookies or account credentials are supplied to it. A blocked normal
product page is unavailable; this adapter does not solve site challenges.
"""

import json
import shutil
import subprocess

from mobile_app.stockx_browser import market_expression, product_page_url
from services.stockx_market_history import MarketHistoryError, _identifier


def create_driver():
    """Use image-owned binaries, without Selenium Manager downloads."""
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service

    chromium = shutil.which("chromium")
    chromedriver = shutil.which("chromedriver")
    if not chromium or not chromedriver:
        raise MarketHistoryError("The installed StockX browser is unavailable.")
    options = webdriver.ChromeOptions()
    options.binary_location = chromium
    options.add_argument("--headless=new")
    options.add_argument("--disable-dev-shm-usage")
    # The existing non-root Fargate container does not support Chrome's Linux
    # sandbox. Never reuse this profile for signed-in browsing or credentials.
    options.add_argument("--no-sandbox")
    options.add_argument("--window-size=1280,900")
    options.page_load_strategy = "eager"
    return webdriver.Chrome(options=options, service=Service(
        executable_path=chromedriver, log_output=subprocess.DEVNULL))


class ChromiumStockxBrowser:
    """The same read/close contract as the local Orca transport.

    StockxSellerMarket serializes access and performs all response validation,
    money parsing, partial-history calculations and five-minute scoped caching.
    Close Chromium after each uncached read to release the small task's memory.
    """

    def __init__(self, *, driver_factory=create_driver):
        self.driver_factory = driver_factory
        self.driver = None

    def read(self, product, scope):
        if scope not in {"product", "size"}:
            raise MarketHistoryError("Choose product or size market data.")
        product_id = _identifier(product.get("product_id"))
        variant_id = _identifier(product.get("variant_id")) if scope == "size" else None
        url = product_page_url(product.get("stockx_url"))
        try:
            from selenium.webdriver.support.ui import WebDriverWait

            if self.driver is None:
                self.driver = self.driver_factory()
                self.driver.set_page_load_timeout(20)
                self.driver.set_script_timeout(32)
            self.driver.get(url)
            WebDriverWait(self.driver, 12).until(lambda driver: driver.execute_script(
                "return Array.from(document.scripts).some(s => s.type === 'application/ld+json');"))
            # Redirects to login, another product, or another host are not a
            # usable matched page. The shared expression also verifies origin
            # and exact JSON-LD SKU before it makes either GraphQL request.
            if self.driver.current_url != url:
                raise ValueError
            expression = market_expression(product_id, variant_id)
            result = self.driver.execute_async_script(
                "const done = arguments[arguments.length - 1];\n"
                "Promise.resolve(" + expression + ").then(\n"
                "value => done({ok: true, value}), () => done({ok: false}));")
            if (not isinstance(result, dict) or result.get("ok") is not True
                    or not isinstance(result.get("value"), str) or len(result["value"]) > 2200000):
                raise ValueError
            raw = json.loads(result["value"])
            if not isinstance(raw, dict):
                raise ValueError
            return raw
        except Exception:
            raise MarketHistoryError(
                "StockX Seller View is unavailable from the server browser. Retry shortly.") from None
        finally:
            self.close()

    def close(self):
        driver, self.driver = self.driver, None
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                # A disconnected driver must not prevent app shutdown or be
                # retained for the next read. Never log its provider message.
                pass
