"""Local rehearsal: safety rules, fakes, and an end-to-end loopback smoke run."""

import io
import json
import os
import re
import threading
import time
from decimal import Decimal
from uuid import uuid4

import pytest

from mobile_app import rehearsal
from mobile_app.rehearsal import RehearsalRefused
from mobile_app import rehearsal_fakes as fakes


DEFAULT = rehearsal.DEFAULT_DATABASE_URL
HEADER = ["Inventory ID", "Location", "Purchase Date", "Status", "Item Type", "Style Code", "Product Name", "Size",
          "Price Paid", "Total Cost", "Receipt Reference", "Sale Date", "Platform", "Payout", "Order Number",
          "Profit", "Margin"]


# --- database URL and environment refusals ---------------------------------------

@pytest.mark.parametrize("url", [
    "sqlite:///inventory.db",
    "postgresql+psycopg://inventoryiq:pw@127.0.0.1:5432/inventoryiq",
    "postgresql+psycopg://inventoryiq:pw@localhost:5432/inventoryiq_rehearsal",
    "postgresql+psycopg://inventoryiq:pw@10.0.0.4:5432/inventoryiq_rehearsal",
    "postgresql+psycopg://u:p@prod.abc.ca-central-1.rds.amazonaws.com:5432/inventoryiq_rehearsal",
    "postgresql+psycopg://inventoryiq:pw@127.0.0.1:5432/inventoryiq_rehearsal?host=10.0.0.4",
    "postgresql+psycopg://inventoryiq:pw@127.0.0.1:5432/rehearsal",
    "postgresql+psycopg://inventoryiq:pw@127.0.0.1:5432/x_rehearsal_copy",
    "not a url",
])
def test_only_a_loopback_rehearsal_database_is_accepted(url):
    with pytest.raises(RehearsalRefused):
        rehearsal.rehearsal_url(url)


def test_default_url_is_the_local_rehearsal_database():
    url = rehearsal.rehearsal_url(DEFAULT)
    assert (url.host, url.database) == ("127.0.0.1", "inventoryiq_rehearsal")


def test_a_database_url_already_pointing_elsewhere_is_refused_without_changes():
    url = rehearsal.rehearsal_url(DEFAULT)
    environ = {"DATABASE_URL": "postgresql+psycopg://u:p@prod.example:5432/inventoryiq", "SHEET_ID": "live"}
    with pytest.raises(RehearsalRefused, match="another database"):
        rehearsal.prepare_environment(url, environ)
    assert environ == {"DATABASE_URL": "postgresql+psycopg://u:p@prod.example:5432/inventoryiq", "SHEET_ID": "live"}


def test_environment_removes_live_settings_and_turns_push_and_live_repricing_off():
    url = rehearsal.rehearsal_url(DEFAULT)
    environ = {"SHEET_ID": "live", "STOCKX_ACCESS_TOKEN": "t", "PHONE_FEED_REQUEST_QUEUE_URL": "q",
               "DATABASE_SECRET_ARN": "arn", "REPRICER_LIVE_ENABLED": "1", "INVENTORYIQ_PUSH_ENABLED": "1"}
    rehearsal.prepare_environment(url, environ)
    assert not {"SHEET_ID", "STOCKX_ACCESS_TOKEN", "PHONE_FEED_REQUEST_QUEUE_URL", "DATABASE_SECRET_ARN"} & set(environ)
    assert environ["DATABASE_URL"] == DEFAULT
    assert environ["REPRICER_LIVE_ENABLED"] == "0" and environ["INVENTORYIQ_PUSH_ENABLED"] == "0"
    assert environ["PYTHON_DOTENV_DISABLED"] == "1"


def test_creating_or_resetting_refuses_a_non_rehearsal_database():
    from sqlalchemy import make_url
    for url in ("postgresql+psycopg://inventoryiq:pw@127.0.0.1:5432/inventoryiq",
                "postgresql+psycopg://inventoryiq:pw@127.0.0.1:5432/postgres"):
        with pytest.raises(RehearsalRefused):
            rehearsal.ensure_database(make_url(url), reset=True)


# --- guards ------------------------------------------------------------------------

def test_guards_make_the_live_sheet_stockx_and_aws_unreachable_then_restore_them():
    import boto3
    import services.sheets as sheets
    import utils.stockx_api as stockx_api
    from services.stockx_selling import StockxSellingReader
    import services.stockx_order_sheet_sync as order_sync
    import mobile_app.business as business

    originals = (sheets.get_inventory_sheet, order_sync.get_inventory_sheet, stockx_api.ensure_valid_token,
                 boto3.client, StockxSellingReader.__init__, business.start_business_app)
    dotenv = os.environ.get("PYTHON_DOTENV_DISABLED")
    guards = rehearsal.RehearsalGuards().install()
    try:
        for call in (sheets.get_inventory_sheet, order_sync.get_inventory_sheet, stockx_api.ensure_valid_token,
                     stockx_api.refresh_access_token, business.start_business_app):
            with pytest.raises(RehearsalRefused):
                call()
        with pytest.raises(RehearsalRefused):
            StockxSellingReader(max_requests=1)
        with pytest.raises(RehearsalRefused):
            boto3.client("sqs", region_name="ca-central-1")
        with pytest.raises(RehearsalRefused):
            boto3.session.Session(region_name="ca-central-1").client("sqs")
        with pytest.raises(RehearsalRefused):
            boto3.client("secretsmanager", region_name="ca-central-1")
    finally:
        guards.uninstall()
    assert (sheets.get_inventory_sheet, order_sync.get_inventory_sheet, stockx_api.ensure_valid_token,
            boto3.client, StockxSellingReader.__init__, business.start_business_app) == originals
    assert os.environ.get("PYTHON_DOTENV_DISABLED") == dotenv


def test_repricer_factories_use_injected_reader_and_sheet_only_in_pairs():
    from mobile_app.standalone_handoff import business_repricer_factories
    with pytest.raises(ValueError):
        business_repricer_factories(live_repricing_approved=False, reader_factory=lambda budget: None)
    with pytest.raises(ValueError):
        business_repricer_factories(live_repricing_approved=False, reader_factory=1, sheet_factory=2)


# --- copied Sheet and synthetic StockX ----------------------------------------------

def test_copied_workbook_keeps_three_tabs_fills_total_cost_and_saves_each_write(tmp_path):
    path = tmp_path / "sheet.json"
    book = fakes.RehearsalWorkbook.create(path, sales_rows=[HEADER], other_rows=[fakes.OTHER_HEADER],
                                          hold_rows=[fakes.HOLD_HEADER])
    with pytest.raises(ValueError):
        fakes.RehearsalWorkbook.create(path, sales_rows=[HEADER], other_rows=[["x"]], hold_rows=[["x"]])
    book.sales.update([["INV-9000001", "S1", "11/16/2026", "Pending", "Footwear", "ZZ0001-903", "ModelA", "10",
                        Decimal("100")]], "A2")
    book.sales.batch_update([{"range": "D2", "values": [["Inventory"]]}])
    reopened = fakes.RehearsalWorkbook(path)
    row = reopened.sales.get_all_values()[1]
    assert row[0] == "INV-9000001" and row[3] == "Inventory" and row[8] == "100.00" and row[9] == "113.00"
    assert set(reopened.tabs()) == {"Sales", "Sales by Other", "ITEMS ON HOLD"}
    assert reopened.sales.col_values(1) == ["Inventory ID", "INV-9000001"]
    assert reopened.sales.get("A1:B2") == [["Inventory ID", "Location"], ["INV-9000001", "S1"]]


def test_synthetic_barcodes_are_checksum_valid_internal_codes():
    from mobile_app.server import valid_gtin
    for gtin in fakes.SYNTHETIC_GTINS.values():
        assert gtin.startswith("2") and valid_gtin(gtin)


def test_synthetic_catalog_serves_only_catalog_reads():
    with pytest.raises(ValueError):
        fakes.fake_stockx_get("https://api.stockx.com/v2/selling/listings")
    with pytest.raises(ValueError):
        fakes.fake_stockx_get("https://example.com/catalog/search")
    reply = fakes.fake_stockx_get("https://api.stockx.com/v2/catalog/products/variants/gtins/"
                                  + fakes.SYNTHETIC_GTINS["samplea"])
    assert reply.status_code == 200 and reply.json()["variantValue"] == "10"
    assert fakes.fake_stockx_get("https://api.stockx.com/v2/catalog/products/variants/gtins/200000000099").status_code == 404


def test_synthetic_seller_view_passes_the_real_market_validator():
    from mobile_app.market import StockxSellerMarket
    catalog, _ = fakes.synthetic_catalogs()
    match = catalog.lookup(fakes.SYNTHETIC_GTINS["samplea"])
    assert match["status"] == "matched" and match["product"]["style_code"] == "ZZ0001-903"
    market = StockxSellerMarket(fakes.FakeSellerBrowser())
    for scope in ("product", "size"):
        assert market.lookup(match["product"], scope, deadline=time.monotonic() + 20)


# --- sign-in, origin and banner ------------------------------------------------------

def _gated_app(phone=False, port=8766):
    from mobile_app.server import create_app
    app = create_app()
    holder = rehearsal.OriginHolder(phone)
    holder.port = port
    rehearsal.protect_rehearsal(app, password="246810", holder=holder)
    if not phone:
        app.extensions["business_auth_origin"] = f"https://127.0.0.1:{port}"
    return app, holder


LOCAL = "http://127.0.0.1:8766"


def _login(client, origin=LOCAL):
    page = client.get(LOCAL + "/preview-login")
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)).group(1)
    return client.post(LOCAL + "/preview-login", data={"password": "246810", "csrf_token": token},
                       headers={"Origin": origin})


def test_banner_is_on_the_login_page_and_every_signed_in_page():
    app, _ = _gated_app()
    client = app.test_client()
    login = client.get(LOCAL + "/preview-login")
    assert rehearsal.BANNER in login.get_data(as_text=True)
    assert _login(client).status_code == 303
    assert client.get(LOCAL + "/").status_code == 302  # intake off here: same redirect as production
    for path in ("/stock", "/research", "/print-test", "/signed-out"):
        response = client.get(LOCAL + path)
        assert response.status_code == 200, path
        text = response.get_data(as_text=True)
        assert 'class="rehearsal-banner"' in text and rehearsal.BANNER in text, path


def test_pages_require_the_password_and_never_accept_other_hosts_or_addresses():
    app, _ = _gated_app()
    client = app.test_client()
    assert client.get(LOCAL + "/stock").status_code == 302
    assert client.get(LOCAL + "/api/stock").status_code == 401
    assert client.get("http://attacker.example/").status_code == 403
    assert client.get(LOCAL + "/", environ_base={"REMOTE_ADDR": "192.168.1.20"}).status_code == 403
    wrong = app.test_client()
    page = wrong.get(LOCAL + "/preview-login").get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    assert wrong.post(LOCAL + "/preview-login", data={"password": "000000", "csrf_token": token},
                      headers={"Origin": LOCAL}).status_code == 401
    assert wrong.post(LOCAL + "/preview-login", data={"password": "246810", "csrf_token": token},
                      headers={"Origin": "http://attacker.example"}).status_code == 403


def test_settings_sign_out_clears_rehearsal_session():
    app, _ = _gated_app()
    client = app.test_client()
    assert _login(client).status_code == 303
    assert b'id="sign-out"' in client.get(LOCAL + "/settings").data
    response = client.post(LOCAL + "/logout", headers={
        "Origin": "https://127.0.0.1:8766", "X-Scan-Request": "1",
    })
    assert response.get_json() == {"signed_out": True}
    assert client.get(LOCAL + "/stock").headers["Location"] == "/preview-login"


def test_phone_mode_serves_only_the_tunnel_host_over_https():
    app, holder = _gated_app(phone=True)
    client = app.test_client()
    tunnel, https = "http://abc.trycloudflare.com", {"X-Forwarded-Proto": "https"}
    assert client.get(tunnel + "/preview-login", headers=https).status_code == 403  # URL not known yet
    holder.public_url = "https://abc.trycloudflare.com"
    assert client.get(tunnel + "/preview-login", headers=https).status_code == 200
    assert client.get(LOCAL + "/preview-login", headers=https).status_code == 403
    assert client.get(tunnel + "/stock").status_code == 403  # plain http


# --- phone mode tunnel output ----------------------------------------------------------

class FakeTunnel:
    def __init__(self, lines, stay_open=True):
        self.stdout = io.StringIO("".join(lines))
        self._stay_open, self.terminated, self.code = stay_open, False, None

    def poll(self):
        return self.code if (self.terminated or not self._stay_open) else None

    def terminate(self):
        self.terminated, self.code = True, 0

    def wait(self, timeout=None):
        return self.code

    def kill(self):
        self.terminate()


def test_phone_mode_prints_the_public_url_on_its_own_line_binds_it_and_stops_the_tunnel(monkeypatch, capsys):
    import subprocess
    lines = ["INF Requesting new quick Tunnel\n",
             "INF |  https://quiet-river-1234.trycloudflare.com                |\n",
             "INF Registered tunnel connection connIndex=0\n"]
    tunnel = FakeTunnel(lines)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: tunnel)
    stop = threading.Event()
    bound = []
    starter = type("Starter", (), {"holder": rehearsal.OriginHolder(True), "bind_public_url": bound.append})()
    starter.holder.port = 8766
    threading.Timer(1.0, stop.set).start()
    rehearsal.run_tunnel("cloudflared.exe", starter, stop)
    out = capsys.readouterr().out.splitlines()
    assert "https://quiet-river-1234.trycloudflare.com" in out
    assert bound == ["https://quiet-river-1234.trycloudflare.com"]
    assert tunnel.terminated and stop.is_set()
    assert not any("246810" in line for line in out)


def test_tunnel_exit_stops_the_rehearsal(monkeypatch, capsys):
    import subprocess
    tunnel = FakeTunnel(["ERR failed to connect\n"], stay_open=False)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: tunnel)
    stop = threading.Event()
    starter = type("Starter", (), {"holder": rehearsal.OriginHolder(True), "bind_public_url": lambda url: None})()
    starter.holder.port = 8766
    rehearsal.run_tunnel("cloudflared.exe", starter, stop)
    assert stop.is_set()
    assert "stopping the rehearsal" in capsys.readouterr().out


# --- PostgreSQL: seed, reset, and the end-to-end loopback smoke run ---------------------

def _postgres():
    url = os.getenv("TEST_POSTGRES_DATABASE_URL")
    if not url:
        pytest.skip("TEST_POSTGRES_DATABASE_URL is not set")
    from sqlalchemy import make_url
    base = make_url(url)
    if base.host != "127.0.0.1":
        pytest.skip("The rehearsal tests need the local Docker PostgreSQL on 127.0.0.1")
    return base


@pytest.fixture
def rehearsal_db(tmp_path):
    from sqlalchemy import create_engine
    base = _postgres()
    name = f"inventoryiq_t{uuid4().hex[:10]}_rehearsal"
    url = base.set(database=name, query={})
    copied = tmp_path / "copied-sales.json"
    copied.write_text(json.dumps([HEADER, ["INV-0000077", "S1", "07/01/2026", "Inventory", "Footwear",
                                           "ZZ0029-903", "Copied row", "8", "90.00", "101.70", "", "", "", "",
                                           "", "", ""]]), encoding="utf-8")
    saved = dict(os.environ)
    os.environ.pop("DATABASE_URL", None)
    guards = []
    try:
        yield {"url": url, "dir": tmp_path / "rehearsal", "copied": copied, "guards": guards}
    finally:
        for guard in guards:
            guard.uninstall()
        os.environ.clear()
        os.environ.update(saved)
        admin = create_engine(base.set(database="postgres", query={}), isolation_level="AUTOCOMMIT")
        try:
            with admin.connect() as connection:  # only this test's own temporary database
                connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            admin.dispose()


def _prepare(db, **options):
    url, guards, workbook, summary = rehearsal.prepare(
        rehearsal.url_text(db["url"]), rehearsal_dir=db["dir"], copied_sales=db["copied"], **options)
    db["guards"].append(guards)
    return url, guards, workbook, summary


def _count_units(url):
    from sqlalchemy import create_engine, func, select
    from services.database_tables import inventory_units
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            return connection.execute(select(func.count()).select_from(inventory_units)).scalar_one()
    finally:
        engine.dispose()


def test_seed_is_idempotent_and_reset_touches_only_the_rehearsal_database(rehearsal_db):
    from sqlalchemy import create_engine, text
    base = _postgres()
    shared = create_engine(base)
    try:
        with shared.connect() as connection:
            before = connection.execute(text("SELECT count(*) FROM pg_database")).scalar_one()
        url, guards, workbook, summary = _prepare(rehearsal_db, seed_data=True)
        assert summary["seeded"] and summary["imported_from_copy"] == 1
        assert summary["pending_sheet_ids"] == [] and summary["reconcile_differences"] == []
        assert all(int(i.removeprefix("INV-")) > rehearsal.ID_FLOOR for i in summary["synthetic_ids"])
        sales = workbook.sales.get_all_values()
        assert "INV-0000077" not in {row[0] for row in sales}  # copied IDs are never reused
        units = _count_units(url)
        file_before = (rehearsal_db["dir"] / "sheet.json").read_bytes()
        guards.uninstall()

        _, guards, _, again = _prepare(rehearsal_db, seed_data=True)
        assert again["seeded"] is False
        assert _count_units(url) == units and (rehearsal_db["dir"] / "sheet.json").read_bytes() == file_before
        guards.uninstall()

        _, guards, _, after_reset = _prepare(rehearsal_db, reset=True)
        assert after_reset["seeded"] is True and _count_units(url) == units
        assert len(list(rehearsal_db["dir"].glob("sheet-before-reset-*.json"))) == 1  # old copy kept
        with shared.connect() as connection:
            assert connection.execute(text("SELECT count(*) FROM pg_database")).scalar_one() == before + 1
            assert connection.execute(text("SELECT 1")).scalar_one() == 1  # the shared test DB is untouched
    finally:
        shared.dispose()


def test_feed_offline_keeps_the_fake_home_pc_off(tmp_path):
    book = fakes.RehearsalWorkbook.create(tmp_path / "sheet.json", sales_rows=[HEADER],
                                          other_rows=[fakes.OTHER_HEADER], hold_rows=[fakes.HOLD_HEADER])
    assert rehearsal.RehearsalWorld(workbook=book, feed_offline=True).pc is None


def _wait(predicate, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    raise AssertionError("timed out")


def test_smoke_scan_intake_stock_repricer_activity_over_loopback(rehearsal_db):
    import requests
    url, _, workbook, _ = _prepare(rehearsal_db, seed_data=True)
    world = rehearsal.RehearsalWorld(workbook=workbook)
    world.pc.step_seconds, world.pc.catalogue_delay = 0.2, 0.2
    starter = rehearsal.RehearsalStarter(url=url, world=world, password="246810", port=0)
    stop = threading.Event()
    failures = []

    def serve():
        try:
            rehearsal.serve(stop, starter, world)
        except BaseException as exc:
            failures.append(exc)
            stop.set()

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        _wait(lambda: starter.ready.is_set() or failures)
        assert not failures, failures
        base = starter.local_url().rstrip("/")
        origin = base
        browser = requests.Session()
        page = browser.get(base + "/preview-login", timeout=10)
        assert rehearsal.BANNER in page.text
        token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
        assert browser.post(base + "/preview-login", data={"password": "246810", "csrf_token": token},
                            headers={"Origin": origin}, allow_redirects=False, timeout=10).status_code == 303
        for path in ("/", "/inventory", "/stock", "/activity", "/operations", "/repricer", "/research"):
            response = browser.get(base + path, timeout=10)
            assert response.status_code == 200 and rehearsal.BANNER in response.text, path
        scan = {"X-Scan-Request": "1", "Origin": origin}

        gtin = fakes.SYNTHETIC_GTINS["modelg"]
        lookup = browser.post(base + "/api/lookup", json={"gtin": gtin}, headers=scan, timeout=20).json()
        assert lookup["status"] == "matched"
        market = browser.post(base + "/api/market", json={"gtin": gtin, "scope": "size"}, headers=scan, timeout=30)
        assert market.status_code == 200, market.text

        csrf = browser.get(base + "/api/inventory", timeout=10).json()["csrf_token"]
        product = lookup["product"]
        purchase = {"request_id": str(uuid4()), "product_name": product["title"], "style_code": product["style_code"],
                    "size": "10.5", "size_system": "", "item_type": "Footwear", "retailer": "S1",
                    "location": "S1", "purchase_date": "2026-11-16", "price_paid": "150.00",
                    "total_cost": "169.50", "currency": "CAD", "quantity": 2, "gtin": gtin,
                    "stockx_product_id": product["product_id"], "stockx_variant_id": product["variant_id"],
                    "receipt_reference": ""}
        review = browser.post(base + "/api/intake/review", json=purchase, headers=scan, timeout=20)
        assert review.status_code == 200, review.text
        confirm = browser.post(base + "/api/intake/confirm", json={
            "purchase": purchase, "review_token": review.json()["review_token"], "acknowledge_duplicates": True},
            headers={**scan, "X-CSRF-Token": review.json()["csrf_token"]}, timeout=20)
        assert confirm.status_code == 201, confirm.text
        ids = confirm.json()["inventory_ids"]
        assert len(ids) == 2 and all(int(i.removeprefix("INV-")) > rehearsal.ID_FLOOR for i in ids)
        sheet_ids = {row[0] for row in fakes.RehearsalWorkbook(workbook.path).sales.get_all_values()}
        assert set(ids) <= sheet_ids  # the copied Sheet, not the live one

        refused = browser.post(base + "/api/intake/review", json={**purchase, "request_id": str(uuid4()),
                                                                  "receipt_reference": "R-1"},
                               headers=scan, timeout=20)
        assert refused.status_code == 400 and "not enabled yet" in refused.json()["error"]

        stock = browser.get(base + "/api/stock", timeout=10).json()
        assert set(ids) <= {unit["inventory_id"] for unit in json.loads(json.dumps(stock)).get("units", [])} or \
            all(i in json.dumps(stock) for i in ids)

        controls = browser.get(base + "/api/operations/repricer/controls", headers=scan, timeout=10).json()
        reviewed = browser.post(base + "/api/operations/repricer/active/review", json={"request_id": uuid4().hex},
                                headers={**scan, "X-CSRF-Token": controls["csrf_token"]}, timeout=30)
        assert reviewed.status_code == 200, reviewed.text
        assert "decreases" in reviewed.json()

        feed = browser.post(base + "/api/feed/scan", json={"request_id": uuid4().hex}, headers=scan, timeout=10)
        assert feed.status_code == 202, feed.text
        _wait(lambda: (browser.get(base + "/api/feed/scan", timeout=10).json().get("scan") or {}).get("status")
              == "completed", seconds=30)
        check_id = uuid4().hex
        check = browser.post(base + "/api/catalogue/check", json={
            "request_id": check_id, "style_code": "ZZ0001-903", "discount_percent": "20"}, headers=scan, timeout=10)
        assert check.status_code == 202, check.text
        _wait(lambda: browser.get(base + f"/api/catalogue/check/{check_id}", timeout=10).json().get("status")
              == "completed", seconds=30)

        first = rehearsal.run_job_now(starter.runtime.engine, "inventory_daily", world)
        assert first.startswith(("succeeded", "needs_review")), first
        assert "already ran" in rehearsal.run_job_now(starter.runtime.engine, "inventory_daily", world)
        with pytest.raises(RehearsalRefused):
            rehearsal.run_job_now(starter.runtime.engine, "activity_digest", world)

        activity = browser.get(base + "/api/activity", timeout=10)
        assert activity.status_code == 200 and activity.json().get("events"), activity.text
    finally:
        stop.set()
        thread.join(timeout=60)
    assert not thread.is_alive()
    assert not failures, failures


@pytest.mark.skipif(os.name != "nt", reason="Windows job objects")
def test_the_tunnel_child_ends_when_its_job_closes():
    import ctypes
    import subprocess
    import sys
    from ctypes import wintypes
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        job = rehearsal._end_with_this_process(child)
        assert job
        ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(job))  # what a killed rehearsal process does
        assert child.wait(timeout=10) is not None
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
