from datetime import datetime, timedelta, timezone
import json

import pytest

from mobile_app.stockx_local_browser import LocalChromeStockxBrowser, create_local_driver
from services.stockx_market_history import MarketHistoryError
from tests.mobile_app.test_market import PID, VID, PRODUCT, raw_market
from tests.mobile_app.test_stockx_chromium import Driver


NOW = datetime(2026, 11, 3, 12, tzinfo=timezone.utc)


def test_visible_dedicated_profile_persists_in_browser_only(monkeypatch, tmp_path):
    from selenium import webdriver
    profile = tmp_path / "dedicated-profile"
    chrome, driver = tmp_path / "chrome.exe", tmp_path / "chromedriver.exe"
    chrome.touch()
    driver.touch()
    monkeypatch.setattr("mobile_app.stockx_local_browser.PROFILE_DIRECTORY", profile)
    captured = {}
    def start(**kwargs):
        captured.update(kwargs)
        return "synthetic-browser"
    monkeypatch.setattr(webdriver, "Chrome", start)
    assert create_local_driver(chrome_binary=chrome, chromedriver=driver) == "synthetic-browser"
    arguments = captured["options"].arguments
    assert "--user-data-dir=" + str(profile.resolve()) in arguments
    assert not any(any(flag in argument for flag in ("headless", "no-sandbox", "debugging", "disable-blink", "user-agent"))
                   for argument in arguments)
    assert profile.is_dir()


def test_fixed_queries_have_request_deadline_and_do_not_close_manual_session():
    driver = Driver()
    browser = LocalChromeStockxBrowser(driver_factory=lambda: driver, clock=lambda: NOW)
    assert browser.read(PRODUCT, "size", deadline=NOW + timedelta(seconds=25)) == raw_market()
    assert browser.driver is driver and not any(call[0] == "quit" for call in driver.calls)
    code = next(call[1] for call in driver.calls if call[0] == "read")
    assert '"deadline_ms": ' + str(int((NOW + timedelta(seconds=23)).timestamp() * 1000)) in code
    assert "value.sku === input.product_id" in code and "GetProductMarketSalesByCondition" in code
    assert all(forbidden not in code for forbidden in ("document.cookie", "localStorage", "Authorization"))
    browser.close()
    assert driver.calls[-1] == ("quit",) and browser.driver is None


def test_expired_request_never_opens_browser():
    browser = LocalChromeStockxBrowser(driver_factory=lambda: pytest.fail("must not start"), clock=lambda: NOW)
    with pytest.raises(MarketHistoryError):
        browser.read(PRODUCT, "size", deadline=NOW)


def test_redirect_or_missing_proof_returns_safe_error_and_preserves_window_for_user():
    driver = Driver()
    driver.current_url = "https://stockx.com/login"
    browser = LocalChromeStockxBrowser(driver_factory=lambda: driver, clock=lambda: NOW)
    with pytest.raises(MarketHistoryError):
        browser.read(PRODUCT, "size")
    assert not any(call[0] == "read" for call in driver.calls)
    assert browser.driver is driver


def test_manual_sign_in_opens_only_fixed_home_page_and_does_not_inspect_credentials():
    driver = Driver()
    browser = LocalChromeStockxBrowser(driver_factory=lambda: driver)
    browser.open_sign_in()
    assert driver.calls == [("page_timeout", 20), ("get", "https://stockx.com")]
    browser.close()


def test_cli_default_has_no_browser_or_aws_actions(monkeypatch, capsys):
    from scripts import run_market_worker
    monkeypatch.setattr(run_market_worker, "create_queue_client", lambda **kwargs: pytest.fail("no AWS"))
    monkeypatch.setattr(run_market_worker, "LocalChromeStockxBrowser", lambda **kwargs: pytest.fail("no browser"))
    assert run_market_worker.main([]) == 0
    assert "No browser or AWS access" in capsys.readouterr().out


def test_cli_manual_sign_in_has_no_queue_access_and_closes_owned_window(monkeypatch):
    from scripts import run_market_worker
    calls = []
    monkeypatch.setattr(run_market_worker, "create_queue_client", lambda **kwargs: pytest.fail("no AWS"))
    browser = type("Browser", (), {"open_sign_in": lambda self: calls.append("open"),
                                   "close": lambda self: calls.append("close")})()
    monkeypatch.setattr(run_market_worker, "LocalChromeStockxBrowser", lambda **kwargs: browser)
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    assert run_market_worker.main(["--open-browser", "--chrome", "fake-chrome", "--chromedriver", "fake-driver"]) == 0
    assert calls == ["open", "close"]


@pytest.mark.parametrize("usable", [True, False])
def test_cli_verify_reads_exact_sample_without_aws_and_rejects_image_only(monkeypatch, capsys, usable):
    from scripts import run_market_worker
    calls = []
    monkeypatch.setattr(run_market_worker, "create_queue_client", lambda **kwargs: pytest.fail("no AWS"))
    raw = json.loads(json.dumps(raw_market()).replace(PID, run_market_worker.VERIFY_PRODUCT["product_id"])
                     .replace(VID, run_market_worker.VERIFY_PRODUCT["variant_id"]))
    raw["fetched_at"] = datetime.now(timezone.utc).isoformat()
    if not usable:
        raw["replies"][1].update(status=403, text="synthetic-private-detail")
    class Browser:
        def open(self):
            calls.append("open")
        def read(self, product, scope, *, deadline):
            assert product == run_market_worker.VERIFY_PRODUCT and scope == "size"
            calls.append("read")
            return raw
        def close(self):
            calls.append("close")
    monkeypatch.setattr(run_market_worker, "LocalChromeStockxBrowser", lambda **kwargs: Browser())
    assert run_market_worker.main(["--verify", "--chrome", "fake-chrome", "--chromedriver", "fake-driver"]) == (0 if usable else 1)
    output = capsys.readouterr().out
    assert ("Verified SampleX 3 / 9W" in output) is usable
    assert "synthetic-private-detail" not in output
    if not usable:
        assert "No market values were accepted" in output
    assert calls == ["open", "read", "close"]
