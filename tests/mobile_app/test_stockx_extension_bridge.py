from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from threading import Event, Thread
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from mobile_app import stockx_extension_bridge
from mobile_app.stockx_extension_bridge import ExtensionStockxBrowser, extension_origin
from services.stockx_market_history import MarketHistoryError
from tests.mobile_app.test_market import PID, VID, PRODUCT, raw_market


EXTENSION_ID = "abcdefghijklmnopabcdefghijklmnop"


def request(port, path, *, origin=None, body=None, extension_id=EXTENSION_ID):
    headers = {"X-InventoryIQ-Extension-ID": extension_id}
    if origin is not None:
        headers["Origin"] = origin
    if body is not None:
        headers["Content-Type"] = "application/json"
    data = json.dumps(body).encode() if body is not None else None
    with urlopen(Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers), timeout=2) as response:
        return response.status, response.read(), dict(response.headers)


def test_extension_id_requires_chrome_id():
    assert extension_origin(EXTENSION_ID) == "chrome-extension://" + EXTENSION_ID
    for value in ("", "default", "A" * 32, "a" * 31, "a" * 33):
        with pytest.raises(MarketHistoryError):
            extension_origin(value)


def test_loopback_accepts_only_installed_extension_origin_and_exact_job():
    browser = ExtensionStockxBrowser(extension_id=EXTENSION_ID, port=0)
    browser.open()
    port = browser.server.server_port
    result = {}
    def read():
        try:
            result["raw"] = browser.read(PRODUCT, "size", deadline=datetime.now(timezone.utc) + timedelta(seconds=5))
        except Exception as exc:
            result["error"] = exc
    thread = Thread(target=read)
    thread.start()
    try:
        for origin in ("https://stockx.com", "chrome-extension://" + "b" * 32):
            with pytest.raises(HTTPError) as error:
                request(port, "/next", origin=origin)
            assert error.value.code == 403
        with pytest.raises(HTTPError) as error:  # Exact ID header is required even without Origin.
            request(port, "/next", extension_id="b" * 32)
        assert error.value.code == 403
        preflight = Request(f"http://127.0.0.1:{port}/result", method="OPTIONS", headers={
            "Origin": browser.origin, "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-inventoryiq-extension-id"})
        with urlopen(preflight, timeout=2) as response:
            assert response.status == 204
            assert response.headers["Access-Control-Allow-Origin"] == browser.origin
        # Chrome sends the extension page's poll without Origin; it must still claim the job.
        status, body, headers = request(port, "/next")
        assert status == 200 and "Access-Control-Allow-Origin" not in headers
        job = json.loads(body)
        assert job["url"] == PRODUCT["stockx_url"]
        assert job["product_id"] == PRODUCT["product_id"]
        assert job["variant_id"] == PRODUCT["variant_id"]
        status, _, _ = request(port, "/next", origin=browser.origin)
        assert status == 204  # A second runner must not repeat the same read.
        with pytest.raises(HTTPError) as error:
            request(port, "/result", origin=browser.origin, body={"job_id": "wrong", "raw": raw_market()})
        assert error.value.code == 409
        raw = raw_market()
        status, _, _ = request(port, "/result", origin=browser.origin, body={"job_id": job["job_id"], "raw": raw})
        assert status == 204
        thread.join(timeout=2)
        assert result == {"raw": raw}
    finally:
        browser.close()
        thread.join(timeout=2)


def test_expired_request_never_opens_loopback_server():
    browser = ExtensionStockxBrowser(extension_id=EXTENSION_ID, port=0)
    with pytest.raises(MarketHistoryError, match="expired"):
        browser.read(PRODUCT, "size", deadline=datetime.now(timezone.utc))
    assert browser.server is None


def test_unpacked_extension_contains_shared_fixed_query(tmp_path):
    from scripts.build_stockx_extension import build
    output = build(tmp_path / "extension")
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["permissions"] == ["scripting"]
    assert manifest["host_permissions"] == ["https://stockx.com/*", "http://127.0.0.1:8765/*"]
    assert (output / "stockx-market-browser.js").read_text(encoding="utf-8") == (
        Path(__file__).resolve().parents[2] / "mobile_app" / "stockx-market-browser.js").read_text(encoding="utf-8")
    assert (output / "runner.html").is_file() and (output / "runner.js").is_file()


def test_extension_cli_verify_uses_loopback_without_chromedriver_or_aws(monkeypatch, capsys):
    from scripts import run_market_worker
    calls = []
    raw = json.loads(json.dumps(raw_market()).replace(PID, run_market_worker.VERIFY_PRODUCT["product_id"])
                     .replace(VID, run_market_worker.VERIFY_PRODUCT["variant_id"]))
    raw["fetched_at"] = datetime.now(timezone.utc).isoformat()
    class Browser:
        def open(self):
            calls.append("open")
        def read(self, product, scope, *, deadline):
            calls.append("read")
            return raw
        def close(self):
            calls.append("close")
    monkeypatch.setattr(run_market_worker, "ExtensionStockxBrowser", lambda **kwargs: Browser())
    monkeypatch.setattr(run_market_worker, "create_queue_client", lambda **kwargs: pytest.fail("no AWS"))
    assert run_market_worker.main(["--verify", "--extension-id", EXTENSION_ID]) == 0
    assert calls == ["open", "read", "close"]
    assert "Verified SampleX 3 / 9W" in capsys.readouterr().out


def test_monotonic_deadline_is_translated_and_capped(monkeypatch):
    from mobile_app import stockx_extension_bridge
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    browser = ExtensionStockxBrowser(extension_id=EXTENSION_ID, clock=lambda: now, port=0)
    deadlines = []
    monkeypatch.setattr(stockx_extension_bridge.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(browser, "read", lambda product, scope, *, deadline: deadlines.append(deadline))
    browser.read_with_deadline(PRODUCT, "size", 103.0)
    browser.read_with_deadline(PRODUCT, "size", 200.0)
    assert deadlines == [now + timedelta(seconds=3), now + timedelta(seconds=25)]


def test_expired_monotonic_deadline_does_not_open_server(monkeypatch):
    from mobile_app import stockx_extension_bridge
    monkeypatch.setattr(stockx_extension_bridge.time, "monotonic", lambda: 100.0)
    browser = ExtensionStockxBrowser(extension_id=EXTENSION_ID, port=0)
    with pytest.raises(MarketHistoryError, match="expired"):
        browser.read_with_deadline(PRODUCT, "size", 99.0)
    assert browser.server is None


def _read_in_thread(browser, seconds):
    result = {}
    def read():
        try:
            result["raw"] = browser.read(PRODUCT, "size", deadline=browser.clock() + timedelta(seconds=seconds))
        except MarketHistoryError as exc:
            result["error"] = str(exc)
    thread = Thread(target=read)
    thread.start()
    return thread, result


def test_timeout_names_the_failing_stage(caplog):
    browser = ExtensionStockxBrowser(extension_id=EXTENSION_ID, port=0)
    try:
        # No runner polling at all.
        thread, result = _read_in_thread(browser, 2.2)
        thread.join(timeout=5)
        assert "Open the InventoryIQ StockX reader tab" in result["error"]
        port = browser.server.server_port

        # The runner polls with another extension's Origin.
        thread, result = _read_in_thread(browser, 2.2)
        for _ in range(3):
            with pytest.raises(HTTPError):
                request(port, "/next", origin="chrome-extension://" + "b" * 32)
        thread.join(timeout=5)
        assert "rejected the Chrome reader" in result["error"]
        assert "stage rejected:poll:origin-mismatch" in caplog.text

        # The runner claims the job but never answers.
        thread, result = _read_in_thread(browser, 2.2)
        for _ in range(20):
            status, body, _ = request(port, "/next", origin=browser.origin)
            if status == 200:
                break
        thread.join(timeout=5)
        assert "did not return Seller View in time" in result["error"]

        # The runner answers with no data.
        thread, result = _read_in_thread(browser, 3)
        for _ in range(20):
            status, body, _ = request(port, "/next", origin=browser.origin)
            if status == 200:
                break
        with pytest.raises(HTTPError) as error:  # Results always need the exact Origin.
            request(port, "/result", body={"job_id": json.loads(body)["job_id"], "raw": None})
        assert error.value.code == 403
        job_id = json.loads(body)["job_id"]
        for bad in ({"job_id": job_id, "raw": None, "stage": "page text"},
                    {"job_id": job_id, "raw": raw_market(), "stage": "identity"}):
            with pytest.raises(HTTPError) as error:  # Only fixed codes, and only with no data.
                request(port, "/result", origin=browser.origin, body=bad)
            assert error.value.code == 400
        request(port, "/result", origin=browser.origin, body={"job_id": job_id, "raw": None, "stage": "identity"})
        thread.join(timeout=5)
        assert "could not read Seller View for this product" in result["error"]
        assert "stage no-data:identity" in caplog.text
        assert PRODUCT["product_id"] not in caplog.text and PRODUCT["stockx_url"] not in caplog.text
    finally:
        browser.close()


def test_offline_reader_stops_waiting_before_the_full_deadline(monkeypatch):
    monkeypatch.setattr(stockx_extension_bridge, "RUNNER_CLAIM_SECONDS", 0.1)
    browser = ExtensionStockxBrowser(extension_id=EXTENSION_ID, port=0)
    thread, result = _read_in_thread(browser, 25)
    try:
        thread.join(timeout=1)
        assert not thread.is_alive()
        assert "Open the InventoryIQ StockX reader tab" in result["error"]
        assert request(browser.server.server_port, "/next")[0] == 204  # The failed read won't run later.
    finally:
        browser.close()
        thread.join(timeout=2)


def test_monitor_starts_and_stops_with_the_listener(monkeypatch):
    monkeypatch.setattr(stockx_extension_bridge, "RUNNER_SILENT_SECONDS", 0.05)
    browser = ExtensionStockxBrowser(extension_id=EXTENSION_ID, port=0)
    launched = Event()
    browser.launch_runner = launched.set
    browser.open()
    monitor = browser.monitor
    try:
        assert launched.wait(2)
    finally:
        browser.close()
    assert not monitor.is_alive()


def recovery_clock(monkeypatch):
    monotonic = [100.0]
    utc = [datetime(2026, 1, 1, tzinfo=timezone.utc)]
    monkeypatch.setattr(time, "monotonic", lambda: monotonic[0])
    browser = ExtensionStockxBrowser(extension_id=EXTENSION_ID, port=0, clock=lambda: utc[0])
    browser.open()
    launches = []
    browser.launch_runner = lambda: launches.append(monotonic[0])

    def advance(seconds, *, asleep=False):
        utc[0] += timedelta(seconds=seconds)
        if not asleep:
            monotonic[0] += seconds

    return browser, launches, advance


def test_monitor_recovers_closed_or_paused_runner_and_rearms_after_chrome_restarts(monkeypatch):
    browser, launches, advance = recovery_clock(monkeypatch)
    try:
        port = browser.server.server_port
        assert request(port, "/next")[0] == 204
        advance(4)
        browser._recover_runner()
        assert not launches
        advance(1)
        browser._recover_runner()
        browser._recover_runner()
        assert launches == [105.0]
        advance(15)
        browser._recover_runner()
        advance(15)
        browser._recover_runner()
        assert launches == [105.0, 120.0]

        assert request(port, "/next")[0] == 204  # The restarted Chrome instance is connected.
        browser._recover_runner()
        assert launches == [105.0, 120.0]
        advance(5)
        browser._recover_runner()
        assert launches == [105.0, 120.0, 140.0]
    finally:
        browser.close()


def test_monitor_recovers_after_sleep_without_monotonic_progress(monkeypatch):
    browser, launches, advance = recovery_clock(monkeypatch)
    try:
        browser._recover_runner()
        advance(15)
        browser._recover_runner()
        advance(120, asleep=True)
        browser._recover_runner(woke=True)
        assert launches == [100.0, 115.0, 115.0]
        port = browser.server.server_port
        assert request(port, "/next")[0] == 204
        browser._recover_runner(woke=True)
        assert launches == [100.0, 115.0, 115.0]
        advance(120, asleep=True)
        browser._recover_runner(woke=True)
        assert launches == [100.0, 115.0, 115.0, 115.0]
    finally:
        browser.close()


def test_new_read_can_retry_recovery_after_a_sustained_outage(monkeypatch):
    monkeypatch.setattr(stockx_extension_bridge, "RUNNER_CLAIM_SECONDS", 0.01)
    browser, launches, advance = recovery_clock(monkeypatch)
    try:
        browser._recover_runner()
        advance(15)
        browser._recover_runner()
        advance(60)
        with pytest.raises(MarketHistoryError, match="StockX reader is offline"):
            browser.read(PRODUCT, "size")
        browser._recover_runner()
        assert launches == [100.0, 115.0, 175.0]
    finally:
        browser.close()


def test_monitor_does_not_open_a_second_runner_while_a_job_is_claimed(monkeypatch):
    browser, launches, advance = recovery_clock(monkeypatch)
    thread, result = _read_in_thread(browser, 25)
    try:
        port = browser.server.server_port
        for _ in range(20):
            status, body, _ = request(port, "/next")
            if status == 200:
                break
        assert status == 200
        advance(8)
        browser._recover_runner()
        assert not launches
        raw = raw_market()
        assert request(port, "/result", origin=browser.origin, body={"job_id": json.loads(body)["job_id"], "raw": raw})[0] == 204
        thread.join(timeout=2)
        assert result == {"raw": raw}
    finally:
        browser.close()
        thread.join(timeout=2)


def test_launcher_uses_only_installed_system_chrome_and_existing_test_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(stockx_extension_bridge.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "Program Files"))
    chrome = tmp_path / "Program Files/Google/Chrome/Application/chrome.exe"
    chrome.parent.mkdir(parents=True)
    chrome.touch()
    extension_id = stockx_extension_bridge.TEST_EXTENSION_ID
    assert stockx_extension_bridge._windows_runner_launcher(extension_id) is None

    preferences = tmp_path / "Local/Google/Chrome/User Data/Profile 99/Preferences"
    preferences.parent.mkdir(parents=True)
    preferences.touch()
    assert stockx_extension_bridge._windows_runner_launcher(EXTENSION_ID) is None
    commands = []
    monkeypatch.setattr(stockx_extension_bridge.subprocess, "Popen", lambda args, **kwargs: commands.append(args))
    stockx_extension_bridge._windows_runner_launcher(extension_id)()
    assert commands == [[str(chrome), "--profile-directory=Profile 99",
                         extension_origin(extension_id) + "/runner.html?recover=1"]]
