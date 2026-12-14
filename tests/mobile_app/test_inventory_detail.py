from decimal import Decimal
import sqlite3
import time

import pytest

from mobile_app.server import create_app
from mobile_app.stock import sqlite_reader, validate_inventory_id
from services.inventory_repository import InventoryRepository, InventoryUnitInput


@pytest.fixture
def detail_stock(tmp_path):
    path = tmp_path / "detail.db"
    repository = InventoryRepository(path)
    repository.create_unit(InventoryUnitInput(location="Private seller", purchase_date="11/01/2026",
        item_type="Footwear", product_name="Synthetic women's shoe", style_code="TEST-001", size="9W",
        price_paid=Decimal("99.99"), total_cost=Decimal("112.99"), receipt_reference="00000123"))
    repository.engine.dispose()
    with sqlite3.connect(path) as db:
        db.execute("UPDATE inventory_units SET sheet_row=17, sheet_sync_status='retry_pending', "
                   "sheet_pending_fields='status,payout', identity_hold='Review duplicate identity', "
                   "stockx_product_id='product-one', stockx_variant_id='variant-one', "
                   "stockx_listing_id='listing-one', order_number='order-one', payout=0, "
                   "platform='Direct', sale_date='11/03/2026', sheet_sync_error='password=DO-NOT-EXPOSE' "
                   "WHERE inventory_id='INV-000001'")
    reader = sqlite_reader(path)
    yield path, reader
    reader.engine.dispose()


def test_saved_detail_and_all_rows_remain_unchanged(detail_stock):
    path, reader = detail_stock
    with sqlite3.connect(path) as db:
        before = list(db.iterdump())
    unit = reader.detail("INV-000001")
    assert unit["price_paid"] == "99.99" and unit["total_cost"] == "112.99"
    assert unit["payout"] == "0.00" and unit["cost_needs_review"] is False
    assert unit["size"] == "9W" and unit["purchase_date"] == "11/01/2026"
    assert unit["receipt_reference"] == "00000123" and unit["sheet_row"] == 17
    assert unit["sheet_sync_status"] == "retry_pending" and unit["sheet_pending_fields"] == "status,payout"
    assert unit["identity_hold"] == "Review duplicate identity"
    assert unit["stockx_listing_id"] == "listing-one" and unit["stockx_variant_id"] == "variant-one"
    assert unit["order_number"] == "order-one" and unit["platform"] == "Direct"
    assert unit["unavailable_fields"] == []
    assert "sheet_sync_error" not in unit and "source_message_id" not in unit
    assert reader.detail("INV-000002") is None
    with sqlite3.connect(path) as db:
        assert list(db.iterdump()) == before


@pytest.mark.parametrize("value", [None, "", "INV-000000", "INV-1", "INV-0000001", "inv-000001",
    " INV-000001", "INV-000001 ", "INV-000001%", "INV-000001' OR 1=1 --", "INV-１２３４５６", "INV-" + "1" * 101])
def test_only_exact_ascii_permanent_ids(value, detail_stock):
    with pytest.raises(ValueError, match="exact inventory ID"):
        validate_inventory_id(value)
    with pytest.raises(ValueError):
        detail_stock[1].detail(value)


def test_old_schema_missing_and_invalid_money_without_migration(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE inventory_units (inventory_id TEXT PRIMARY KEY, product_name TEXT, "
                   "style_code TEXT, size TEXT, item_type TEXT, location TEXT, purchase_date TEXT, "
                   "price_paid TEXT, total_cost TEXT, status TEXT)")
        db.execute("INSERT INTO inventory_units VALUES ('INV-1000000','Manual shoe','MANUAL','6Y',"
                   "'Footwear','S1','10/01/2026','N/A','NaN','Pending')")
        before = list(db.iterdump())
    reader = sqlite_reader(path)
    try:
        unit = reader.detail("INV-1000000")
        assert unit["price_paid"] is None and unit["total_cost"] is None and unit["cost_needs_review"]
        assert unit["stockx_listing_id"] is None and "stockx_listing_id" in unit["unavailable_fields"]
        assert unit["sheet_sync_status"] is None and "sheet_sync_status" in unit["unavailable_fields"]
        with sqlite3.connect(path) as db:
            assert list(db.iterdump()) == before
    finally:
        reader.engine.dispose()


@pytest.mark.parametrize("mode", ["local_test", "business_readonly"])
def test_detail_routes_exact_id_modes_and_methods(detail_stock, mode):
    client = create_app(inventory_browser=detail_stock[1], inventory_mode=mode).test_client()
    reply = client.get("/api/stock/INV-000001")
    assert reply.status_code == 200 and reply.get_json()["read_only"] is True
    assert reply.get_json()["mode"] == mode and reply.get_json()["unit"]["sheet_row"] == 17
    assert "DO-NOT-EXPOSE" not in reply.text
    assert reply.headers["Cache-Control"] == "no-store"
    assert client.get("/stock/INV-000001").status_code == 200
    assert client.get("/assets/inventory-detail.mjs").mimetype == "text/javascript"
    assert client.get("/api/stock/INV-000002").status_code == 404
    assert client.get("/api/stock/INV-000001?query=INV-000002").status_code == 400
    assert client.get("/api/stock/INV-000001%25").status_code == 400
    assert client.get("/stock/INV-000000").status_code == 400
    for method in ("post", "put", "patch", "delete"):
        assert getattr(client, method)("/api/stock/INV-000001", json={}).status_code == 405


def test_detail_read_errors_are_safe(caplog):
    class BrokenReader:
        def detail(self, inventory_id):
            raise RuntimeError("password=DO-NOT-EXPOSE")
    reply = create_app(inventory_browser=BrokenReader()).test_client().get("/api/stock/INV-000001")
    assert reply.status_code == 503
    assert "DO-NOT-EXPOSE" not in reply.text + caplog.text
    assert create_app().test_client().get("/api/stock/INV-000001").status_code == 503


def test_business_login_protects_detail_page_api_and_asset(detail_stock):
    from mobile_app.business_auth import protect_business
    app = create_app(inventory_browser=detail_stock[1], inventory_mode="business_readonly")
    protect_business(app, origin="https://inventory.example", issuer="https://cognito-idp.ca-central-1.amazonaws.com/ca-central-1_Test",
        client_id="test123", allowed_emails=["owner@example.test"], session_key="s" * 64)
    client = app.test_client()
    assert client.get("/stock/INV-000001").status_code == 302
    assert client.get("/api/stock/INV-000001").status_code == 401
    assert client.get("/assets/inventory-detail.mjs").status_code == 302
    with client.session_transaction(base_url="https://inventory.example") as state:
        state["business_user"] = "owner"
        state["business_until"] = int(time.time()) + 60
    assert client.get("/api/stock/INV-000001", base_url="https://inventory.example").status_code == 200


def test_local_detail_uses_only_explicit_isolated_database(tmp_path, monkeypatch):
    from mobile_app import inventory
    monkeypatch.setattr(inventory, "LOCAL_DATABASE", tmp_path / "isolated.db")
    monkeypatch.setenv("DATABASE_URL", "postgresql://must-not-connect/live")
    local = inventory.LocalInventory()
    try:
        assert local.detail("INV-000001") is None
        assert local.repository.database_path == tmp_path / "isolated.db"
    finally:
        local.repository.engine.dispose()
        local._browser.engine.dispose()
