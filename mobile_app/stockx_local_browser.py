"""Visible local Chrome companion; credentials remain in its dedicated profile."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess

from mobile_app.stockx_browser import market_expression, product_page_url
from services.stockx_market_history import MarketHistoryError, _identifier


PROFILE_DIRECTORY = Path(__file__).resolve().parent / ".local" / "market-chrome-profile"


def create_local_driver(*, chrome_binary, chromedriver):
    """Use only the app-owned profile and explicitly selected installed binaries."""
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service

    if not Path(chrome_binary).is_file() or not Path(chromedriver).is_file():
        raise MarketHistoryError("Installed Chrome and a matching ChromeDriver are required.")
    PROFILE_DIRECTORY.mkdir(parents=True, exist_ok=True)
    options = webdriver.ChromeOptions()
    options.binary_location = str(Path(chrome_binary).resolve())
    options.add_argument("--user-data-dir=" + str(PROFILE_DIRECTORY.resolve()))
    options.add_argument("--window-size=1280,900")
    options.page_load_strategy = "eager"
    return webdriver.Chrome(options=options, service=Service(
        executable_path=str(Path(chromedriver).resolve()), log_output=subprocess.DEVNULL))


class LocalChromeStockxBrowser:
    """Keep one visible browser open for manual sign-in and serial market reads.

    No browser session, cookie, token or arbitrary script is accepted from a
    queue message. Each market read runs only the shared fixed query expression.
    """

    def __init__(self, *, driver_factory, clock=None):
        self.driver_factory = driver_factory
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.driver = None

    def open(self):
        if self.driver is None:
            try:
                self.driver = self.driver_factory()
            except Exception:
                raise MarketHistoryError("The dedicated local Chrome browser could not start.") from None

    def open_sign_in(self):
        self.open()
        try:
            self.driver.set_page_load_timeout(20)
            self.driver.get("https://stockx.com")
        except Exception:
            raise MarketHistoryError("Open StockX manually in the dedicated Chrome window to sign in.") from None

    def read(self, product, scope, *, deadline=None):
        if scope not in {"product", "size"}:
            raise MarketHistoryError("Choose product or size market data.")
        product_id = _identifier(product.get("product_id"))
        variant_id = _identifier(product.get("variant_id")) if scope == "size" else None
        url = product_page_url(product.get("stockx_url"))
        deadline = deadline or self.clock() + timedelta(seconds=25)
        if not isinstance(deadline, datetime) or deadline.tzinfo is None:
            raise MarketHistoryError("A market request needs an aware deadline.")

        def budget(maximum):
            # Reserve time for validation and publishing the result. Shared JS
            # also aborts pending fetches before this deadline.
            remaining = (deadline - self.clock()).total_seconds() - 1.5
            if remaining <= 0:
                raise ValueError
            return min(maximum, remaining)

        stage = "opening the product page"
        try:
            from selenium.webdriver.support.ui import WebDriverWait

            budget(25)
            self.open()
            self.driver.set_page_load_timeout(budget(8))
            if self.driver.current_url != url:
                self.driver.get(url)
            stage = "checking the product page"
            WebDriverWait(self.driver, budget(8)).until(lambda driver: driver.execute_script(
                "return Array.from(document.scripts).some(s => s.type === 'application/ld+json');"))
            if self.driver.current_url != url:
                raise ValueError
            self.driver.set_script_timeout(budget(25))
            script_deadline = deadline - timedelta(seconds=2)
            stage = "reading Seller View"
            expression = market_expression(product_id, variant_id,
                                           deadline_ms=int(script_deadline.timestamp() * 1000))
            result = self.driver.execute_async_script(
                "const done = arguments[arguments.length - 1];\n"
                "Promise.resolve(" + expression + ").then(\n"
                "value => done({ok: true, value}), () => done({ok: false}));")
            budget(25)
            if (not isinstance(result, dict) or result.get("ok") is not True
                    or not isinstance(result.get("value"), str) or len(result["value"].encode("utf-8")) > 200000):
                raise ValueError
            raw = json.loads(result["value"])
            if not isinstance(raw, dict):
                raise ValueError
            return raw
        except Exception:
            raise MarketHistoryError(
                f"Seller View is unavailable while {stage}. Check the dedicated Chrome window and sign in manually if needed.") from None

    def close(self):
        driver, self.driver = self.driver, None
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
