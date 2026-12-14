from decimal import Decimal
import sqlite3

import pytest
from sqlalchemy.exc import OperationalError

from mobile_app.server import create_app
from mobile_app.stock import InventoryBrowser, money, sqlite_reader
from services.inventory_repository import InventoryRepository, InventoryUnitInput


@pytest.fixture
def stock(tmp_path):
    path = tmp_path / "business.db"
    repository = InventoryRepository(path)
    for name, size, source, status, reference in [
        ("Synthetic women's shoe", "9W", "S1", "Pending", "0000123"),
        ("Synthetic GS shoe", "6Y", "S2", "Sold", "REF_100%"),
        ("Synthetic apparel", "M", "Private seller", "Pending", ""),
    ]:
        repository.create_unit(InventoryUnitInput(location=source, purchase_date="10/31/2026", item_type="Footwear",
            style_code="TEST-001", product_name=name, size=size, price_paid=Decimal("10.00"),
            total_cost=Decimal("10.50"), status=status, receipt_reference=reference))
    repository.engine.dispose()
    reader = sqlite_reader(path)
    yield path, reader
    reader.engine.dispose()


def test_existing_units_not_only_phone_batches_and_whole_database_unchanged(stock):
    path, reader = stock
    with sqlite3.connect(path) as db:
        before = list(db.iterdump())
    page = reader.browse()
    assert page["total"] == page["matched"] == 3
    assert page["statuses"] == ["Pending", "Sold"]
    assert page["units"][2]["receipt_reference"] == "0000123"
    assert page["units"][0]["total_cost"] == "10.50"
    with sqlite3.connect(path) as db:
        assert list(db.iterdump()) == before
    with reader.engine.begin() as connection, pytest.raises(OperationalError):
        connection.exec_driver_sql("UPDATE inventory_units SET total_cost=0")


def test_exact_market_identity_lookup_is_readonly_and_never_matches_substrings(stock):
    path, reader = stock
    with sqlite3.connect(path) as db:
        before = list(db.iterdump())
    unit = reader.get("INV-000001")
    assert unit["inventory_id"] == "INV-000001" and unit["size"] == "9W"
    assert set(unit) == {"inventory_id", "product_name", "style_code", "size", "stockx_product_id", "stockx_variant_id"}
    assert reader.get("INV-999999") is None
    with pytest.raises(ValueError):
        reader.get("INV-000001%")
    with sqlite3.connect(path) as db:
        assert list(db.iterdump()) == before


@pytest.mark.parametrize("query,expected", [
    ("inv-000002", ["INV-000002"]), ("WOMEN'S", ["INV-000001"]), ("9W", ["INV-000001"]),
    ("private", ["INV-000003"]), ("0000123", ["INV-000001"]), ("REF_100%", ["INV-000002"]),
    ("test-001", ["INV-000003", "INV-000002", "INV-000001"]), ("%", ["INV-000002"]),
    ("' OR 1=1 --", []), ("\\", []),
])
def test_literal_case_insensitive_search(stock, query, expected):
    assert [row["inventory_id"] for row in stock[1].browse(query=query)["units"]] == expected


def test_status_and_id_cursor_paging(stock):
    reader = stock[1]
    first = reader.browse(status="Pending", limit=1)
    assert first["matched"] == 2 and first["next_after"] == "INV-000003"
    second = reader.browse(status="Pending", limit=1, after=first["next_after"])
    assert [row["inventory_id"] for row in second["units"]] == ["INV-000001"]
    assert second["next_after"] is None
    assert reader.browse(after="INV-999999")["units"] == []


def test_active_view_is_inventory_and_consigned_and_all_view_preserves_legacy(stock):
    reader = stock[1]
    active = reader.browse(view="active")
    assert active["matched"] == 0 and active["units"] == []
    assert reader.browse(view="all")["total"] == 3
    with pytest.raises(ValueError):
        reader.browse(view="deleted")


def test_old_schema_and_missing_money_are_read_without_migration(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE inventory_units (inventory_id TEXT PRIMARY KEY, product_name TEXT, style_code TEXT, size TEXT, item_type TEXT, location TEXT, purchase_date TEXT, price_paid REAL, total_cost REAL, status TEXT)")
        db.execute("INSERT INTO inventory_units VALUES ('INV-000001','Old product','OLD','7Y','Footwear','S1','10/01/2026',NULL,NULL,'Pending')")
        before = list(db.iterdump())
    reader = sqlite_reader(path)
    try:
        unit = reader.browse()["units"][0]
        assert unit["receipt_reference"] is None and unit["total_cost"] is None
        assert unit["cost_needs_review"] is True
        identity = reader.get("INV-000001")
        assert identity["stockx_product_id"] is identity["stockx_variant_id"] is None
        with sqlite3.connect(path) as db:
            assert list(db.iterdump()) == before
    finally:
        reader.engine.dispose()


def test_reader_does_not_create_missing_database(tmp_path):
    path = tmp_path / "missing.db"
    with pytest.raises(FileNotFoundError):
        sqlite_reader(path)
    assert not path.exists()


@pytest.mark.parametrize("value", [None, "", "N/A", "-", "NaN", "Infinity", "-1", "0", "invalid"])
def test_uncertain_cost_is_not_zero(value):
    assert money(value) is None


def test_money_rounding():
    assert money("10.505") == "10.51"


def test_api_and_readonly_mode_cannot_receive_writer(stock):
    reader = stock[1]
    with pytest.raises(ValueError, match="read-only"):
        create_app(inventory_browser=reader, inventory_mode="business_readonly", inventory=object())
    client = create_app(inventory_browser=reader, inventory_mode="business_readonly").test_client()
    result = client.get("/api/stock?query=6Y&status=Sold").get_json()
    assert result["mode"] == "business_readonly" and result["read_only"]
    assert result["matched"] == 1
    assert client.post("/api/stock", json={}).status_code == 405
    for query in ["limit=0", "limit=101", "limit=no", "query=" + "x" * 201, "status=" + "x" * 101, "query=a&query=b", "unknown=x"]:
        assert client.get("/api/stock?" + query).status_code == 400
    assert client.get("/stock").status_code == 200
    assert client.get("/assets/stock.mjs").mimetype == "text/javascript"
    assert create_app().test_client().get("/api/stock").status_code == 503


def test_error_does_not_disclose_database_details(caplog):
    class BrokenReader:
        def browse(self, **kwargs):
            raise RuntimeError("password=not-for-browser")
    response = create_app(inventory_browser=BrokenReader()).test_client().get("/api/stock")
    assert response.status_code == 503
    assert "not-for-browser" not in response.text + caplog.text


def test_local_preview_reader_ignores_live_environment(tmp_path, monkeypatch):
    from mobile_app import inventory
    monkeypatch.setattr(inventory, "LOCAL_DATABASE", tmp_path / "preview.db")
    monkeypatch.setenv("DATABASE_URL", "postgresql://must-not-connect/live")
    local = inventory.LocalInventory()
    try:
        assert local.browse()["total"] == 0
    finally:
        local.repository.engine.dispose()
        local._browser.engine.dispose()


def test_purchase_date_order_and_pagination_across_formats_and_invalid_dates(stock):
    path, reader = stock
    with sqlite3.connect(path) as db:
        db.execute("UPDATE inventory_units SET purchase_date = CASE inventory_id WHEN 'INV-000001' THEN '2026-02-30' WHEN 'INV-000002' THEN '11/01/2026' ELSE '2026-11-01' END")
    first = reader.browse(limit=1)
    second = reader.browse(limit=1, after=first["next_after"])
    third = reader.browse(limit=1, after=second["next_after"])
    assert [p["units"][0]["inventory_id"] for p in (first, second, third)] == ["INV-000003", "INV-000002", "INV-000001"]
    assert third["next_after"] is None
