from copy import deepcopy
import json

import pytest

from mobile_app.market import StockxSellerMarket
from mobile_app.stockx_chromium import ChromiumStockxBrowser, create_driver
from services.stockx_market_history import MarketHistoryError
from tests.mobile_app.test_market import PRODUCT, PID, VID, raw_market


class Driver:
    def __init__(self, result=None):
        self.calls = []
        self.current_url = PRODUCT["stockx_url"]
        self.result = result if result is not None else {"ok": True, "value": json.dumps(raw_market())}

    def set_page_load_timeout(self, value):
        self.calls.append(("page_timeout", value))

    def set_script_timeout(self, value):
        self.calls.append(("script_timeout", value))

    def get(self, url):
        self.calls.append(("get", url))

    def execute_script(self, script):
        self.calls.append(("wait", script))
        return True

    def execute_async_script(self, script):
        self.calls.append(("read", script))
        return deepcopy(self.result)

    def quit(self):
        self.calls.append(("quit",))


def test_read_reuses_fixed_expression_and_frees_browser_after_observation():
    driver = Driver()
    browser = ChromiumStockxBrowser(driver_factory=lambda: driver)
    assert browser.driver is None
    assert browser.read(PRODUCT, "size") == raw_market()
    assert browser.driver is None
    assert driver.calls[:3] == [("page_timeout", 20), ("script_timeout", 32), ("get", PRODUCT["stockx_url"])]
    script = next(call[1] for call in driver.calls if call[0] == "read")
    assert '"product_id": "' + PID in script and '"variant_id": "' + VID in script
    assert "value.sku === input.product_id" in script
    assert "GetProductMarketCards" in script and "GetProductMarketSalesByCondition" in script
    assert "viewerContext: 'SELLER'" in script and "currencyCode: 'CAD'" in script
    assert "document.cookie" not in script and "localStorage" not in script and "Authorization" not in script
    assert driver.calls[-1] == ("quit",)
    browser.close()
    assert driver.calls.count(("quit",)) == 1


def test_product_scope_uses_no_variant_and_existing_report_validation_cache():
    driver = Driver({"ok": True, "value": json.dumps(raw_market("product"))})
    market = StockxSellerMarket(ChromiumStockxBrowser(driver_factory=lambda: driver))
    result = market.lookup(PRODUCT, "product")
    assert result["scope"] == "product" and result["variant_id"] is None
    assert result["status"] == "partial" and result["observed_sales_count"] == 2
    assert result["sales_count"] is None
    assert market.lookup(PRODUCT, "product") == result
    script = next(call[1] for call in driver.calls if call[0] == "read")
    assert '"variant_id": null' in script
    assert driver.calls.count(("quit",)) == 1


@pytest.mark.parametrize("change,scope", [
    ({"stockx_url": "https://evil.test/shoe"}, "size"),
    ({"stockx_url": "https://stockx.com/login"}, "size"),
    ({"stockx_url": "https://stockx.com/shoe?q=x"}, "size"),
    ({"product_id": "invalid"}, "size"),
    ({"variant_id": None}, "size"),
    ({}, "buyer"),
])
def test_bad_identity_is_rejected_without_starting_browser(change, scope):
    browser = ChromiumStockxBrowser(driver_factory=lambda: pytest.fail("must not start"))
    with pytest.raises(MarketHistoryError):
        browser.read({**PRODUCT, **change}, scope)


@pytest.mark.parametrize("url", ["https://stockx.com/login", "https://evil.test/shoe", "https://stockx.com/another-product"])
def test_redirects_never_trigger_graphql(url):
    driver = Driver()
    driver.current_url = url
    with pytest.raises(MarketHistoryError):
        ChromiumStockxBrowser(driver_factory=lambda: driver).read(PRODUCT, "size")
    assert not any(call[0] == "read" for call in driver.calls)
    assert driver.calls[-1] == ("quit",)


@pytest.mark.parametrize("result", [
    {"ok": False, "error": "synthetic-private-detail"},
    {"ok": True, "value": None},
    {"ok": True, "value": "not-json"},
    {"ok": True, "value": "[]"},
    {"ok": True, "value": "x" * 2200001},
])
def test_blocked_page_and_invalid_replies_fail_closed_and_clean_up(result):
    driver = Driver(result)
    browser = ChromiumStockxBrowser(driver_factory=lambda: driver)
    with pytest.raises(MarketHistoryError) as error:
        browser.read(PRODUCT, "size")
    assert "synthetic-private-detail" not in str(error.value)
    assert browser.driver is None and driver.calls[-1] == ("quit",)


@pytest.mark.parametrize("stage", ["startup", "navigation", "wait", "query", "timeout_setup"])
def test_driver_failures_are_safe_and_next_read_can_start_fresh(stage):
    driver = Driver()
    def fail(*args):
        raise RuntimeError("synthetic-private-detail")
    factory = lambda: driver
    if stage == "startup":
        factory = fail
    else:
        setattr(driver, {"navigation": "get", "wait": "execute_script", "query": "execute_async_script",
                         "timeout_setup": "set_script_timeout"}[stage], fail)
    browser = ChromiumStockxBrowser(driver_factory=factory)
    with pytest.raises(MarketHistoryError) as error:
        browser.read(PRODUCT, "size")
    assert "synthetic-private-detail" not in str(error.value)
    assert browser.driver is None
    if stage != "startup":
        assert driver.calls[-1] == ("quit",)
    browser.driver_factory = Driver
    assert browser.read(PRODUCT, "size") == raw_market()


def test_unverified_context_is_rejected_by_shared_market_validator():
    data = raw_market()
    data["replies"][1]["variables"]["viewerContext"] = "BUYER"
    driver = Driver({"ok": True, "value": json.dumps(data)})
    with pytest.raises(MarketHistoryError):
        StockxSellerMarket(ChromiumStockxBrowser(driver_factory=lambda: driver)).lookup(PRODUCT, "size")
    assert driver.calls[-1] == ("quit",)


def test_image_owned_binaries_and_temporary_headless_profile_only(monkeypatch):
    from selenium import webdriver
    monkeypatch.setattr("mobile_app.stockx_chromium.shutil.which", lambda name: "/usr/bin/" + name)
    captured = {}
    def chrome(**kwargs):
        captured.update(kwargs)
        return "synthetic-driver"
    monkeypatch.setattr(webdriver, "Chrome", chrome)
    assert create_driver() == "synthetic-driver"
    assert captured["options"].binary_location == "/usr/bin/chromium"
    assert captured["service"].path == "/usr/bin/chromedriver"
    arguments = captured["options"].arguments
    assert "--headless=new" in arguments and "--disable-dev-shm-usage" in arguments
    assert not any("user-data-dir" in value or "debugging" in value or "user-agent" in value for value in arguments)


def test_missing_image_binaries_do_not_download_a_driver(monkeypatch):
    from selenium import webdriver
    monkeypatch.setattr("mobile_app.stockx_chromium.shutil.which", lambda name: None)
    monkeypatch.setattr(webdriver, "Chrome", lambda **kwargs: pytest.fail("must not download"))
    with pytest.raises(MarketHistoryError):
        create_driver()
