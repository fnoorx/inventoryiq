"""Guard and PostgreSQL transaction checks for rehearsal-only packing."""
import os
from uuid import uuid4

import pytest
from sqlalchemy import MetaData, create_engine, make_url, select
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateTable

from mobile_app.cartons import IsolatedCartonPacking
from mobile_app.isolated_receiving import IsolatedReceiving
from mobile_app.shipments import IsolatedShipments
from services.database_tables import (activity_events, inventory_audit, inventory_units, packing_cartons,
    packing_items, app_sales, app_sale_items, app_shipments, carton_shipments)
from mobile_app.rehearsal_fakes import RehearsalWorkbook
from mobile_app.rehearsal_workflows import WorkbookSalesCopy
from mobile_app.shipping_preview import ShippingRequest
from tests.mobile_app.test_isolated_sheet_intake import HEADERS

URL = os.getenv("TEST_REHEARSAL_DATABASE_URL", "").strip()


@pytest.mark.parametrize("url", [
    "postgresql+psycopg://u:p@localhost/safe_rehearsal",
    "postgresql+psycopg://u:p@127.0.0.1/production",
    "sqlite:///test_rehearsal",
])
@pytest.mark.parametrize("controller", [IsolatedCartonPacking, IsolatedReceiving, IsolatedShipments])
def test_rehearsal_rejects_unapproved_database_without_connecting(url, controller):
    engine = create_engine(url)
    try:
        options = {"sheet": object()} if controller is IsolatedReceiving else {}
        with pytest.raises(ValueError):
            controller(engine=engine, scope="business_rehearsal", test_database_path=None, **options)
    finally:
        engine.dispose()


@pytest.mark.skipif(not URL, reason="TEST_REHEARSAL_DATABASE_URL is not configured")
def test_postgres_receive_pack_and_shipment_with_shared_workbook(tmp_path):
    url = make_url(URL)
    if url.get_backend_name() != "postgresql" or url.host != "127.0.0.1" or not (url.database or "").endswith("_rehearsal"):
        pytest.fail("Supply an explicit loopback rehearsal database.")
    engine = create_engine(url, poolclass=StaticPool)
    try:
        metadata = MetaData()
        with engine.begin() as c:
            for table in (inventory_units, inventory_audit, activity_events, packing_cartons,
                          packing_items, app_sales, app_sale_items, app_shipments, carton_shipments):
                temporary = table.to_metadata(metadata)
                temporary._prefixes.append("TEMPORARY")
                c.execute(CreateTable(temporary))
            c.execute(inventory_units.insert().values(
                inventory_id="INV-000001", location="test", purchase_date="2026-11-16",
                item_type="Footwear", style_code="TEST", product_name="Test", size="9",
                price_paid=10, total_cost=11, status="Pending", sheet_sync_status="synced",
                created_at="2026-11-16", updated_at="2026-11-16"))
        row = ["INV-000001", "test", "2026-11-16", "Pending", "Footwear", "TEST", "Test", "9",
               "10.00", "11.00", "", "", "", "", "", ""]
        workbook = RehearsalWorkbook.create(tmp_path / "sheet.json", sales_rows=[HEADERS[:], row],
                                             other_rows=[["Style"]], hold_rows=[["Style"]])
        sheet = WorkbookSalesCopy(workbook)
        common = dict(engine=engine, scope="business_rehearsal", test_database_path=None)
        receiving = IsolatedReceiving(**common, sheet=sheet)
        review = receiving.review(owner="owner", inventory_id="INV-000001")
        request_id = uuid4().hex
        saved = receiving.confirm(owner="owner", inventory_id="INV-000001", request_id=request_id,
                                  review_token=review["review_token"], physical_possession=True)
        assert saved["mirror_state"] == "synced"
        assert receiving.confirm(owner="owner", inventory_id="INV-000001", request_id=request_id,
                                 review_token="expired", physical_possession=True) == saved
        assert workbook.tabs()["Sales"][1][HEADERS.index("Status")] == "Inventory"
        assert RehearsalWorkbook(workbook.path).tabs() == workbook.tabs()

        packing = IsolatedCartonPacking(**common)
        carton = packing.create(owner="owner", label="test", request_id=uuid4().hex)["carton_id"]
        review = packing.review_pack(owner="owner", carton_id=carton, inventory_id="INV-000001")
        packing.confirm_pack(owner="owner", carton_id=carton, inventory_id="INV-000001", request_id=uuid4().hex,
            review_token=review["review_token"], physical_pair_confirmed=True, fit_confirmed=True)
        review = packing.review_seal(owner="owner", carton_id=carton)
        packing.confirm_seal(owner="owner", carton_id=carton, request_id=uuid4().hex,
            review_token=review["review_token"], physical_contents_confirmed=True, fit_confirmed=True)
        sale_id = uuid4().hex
        with engine.begin() as c:
            c.execute(inventory_units.update().values(status="Sold"))
            c.execute(app_sales.insert().values(sale_id=sale_id, request_id=uuid4().hex, owner="owner",
                channel="direct", state="sold", sold_at="2026-11-16", item_price="20.00",
                mirror_state="awaiting_net", review_fingerprint="test", old_values_json="{}", created_at="2026-11-16"))
            c.execute(app_sale_items.insert().values(sale_id=sale_id, inventory_id="INV-000001"))
        shipments = IsolatedShipments(**common)
        shipment = ShippingRequest("INV-000001", sale_id, carton, "labelled", "Test Carrier", None, "TEST-1234")
        review = shipments.review(owner="owner", shipment=shipment)
        request_id = uuid4().hex
        saved = shipments.confirm(owner="owner", shipment=shipment, request_id=request_id, review_token=review["review_token"])
        assert saved["scope"] == "business_rehearsal"
        assert shipments.confirm(owner="owner", shipment=shipment, request_id=request_id, review_token="expired") == saved
        legacy = shipments.search(owner="owner", query="TEST-1234", offset=0)["shipments"]
        assert [row["shipment_id"] for row in legacy] == [saved["shipment_id"]]
        with engine.begin() as c:
            c.execute(inventory_units.insert().values(
                inventory_id="INV-000002", location="test", purchase_date="2026-11-16",
                item_type="Footwear", style_code="NEW", product_name="Test runner", size="10",
                price_paid=10, total_cost=11, status="Inventory", sheet_sync_status="synced",
                created_at="2026-11-16", updated_at="2026-11-16"))
        carton = packing.create(owner="owner", label="Runner carton", request_id=uuid4().hex)["carton_id"]
        available = packing.available_pairs(owner="owner", carton_id=carton, query="runner")["pairs"]
        assert [row["inventory_id"] for row in available] == ["INV-000002"]
        packing.confirm_pack(owner="owner", carton_id=carton, inventory_id="INV-000002", request_id=uuid4().hex)
        assert packing.available_pairs(owner="owner", carton_id=carton)["pairs"] == []
        details = packing.get(owner="owner", carton_id=carton)
        shipped = packing.ship(owner="owner", carton_id=carton, confirmation=details["confirmation"])
        matches = shipments.search(owner="owner", query="test runner 10", offset=0)["shipments"]
        assert [row["shipment_id"] for row in matches] == [shipped["shipment_id"]]
        with engine.connect() as c:
            assert len(c.execute(select(app_shipments)).all()) == 1
    finally:
        engine.dispose()


def test_receiving_rejects_non_copied_sheet_even_on_rehearsal_database():
    engine = create_engine("postgresql+psycopg://u:p@127.0.0.1/safe_rehearsal")
    try:
        with pytest.raises(ValueError, match="shared copied workbook adapter"):
            IsolatedReceiving(engine=engine, scope="business_rehearsal", test_database_path=None, sheet=object())
    finally:
        engine.dispose()


@pytest.mark.skipif(not URL, reason="TEST_REHEARSAL_DATABASE_URL is not configured")
def test_postgres_carton_retry_and_stale_review_use_temporary_tables():
    url = make_url(URL)
    if url.get_backend_name() != "postgresql" or url.host != "127.0.0.1" or not (url.database or "").endswith("_rehearsal"):
        pytest.fail("Supply an explicit loopback rehearsal database.")
    engine = create_engine(url, poolclass=StaticPool)
    try:
        metadata = MetaData()
        with engine.begin() as connection:
            for table in (inventory_units, packing_cartons, packing_items, activity_events):
                temporary = table.to_metadata(metadata)
                temporary._prefixes.append("TEMPORARY")
                connection.execute(CreateTable(temporary))
            connection.execute(inventory_units.insert().values(
                inventory_id="INV-000001", location="test", purchase_date="2026-11-16",
                item_type="Footwear", style_code="TEST", product_name="Test", size="9",
                price_paid=10, total_cost=11, status="Inventory", sheet_sync_status="synced",
                created_at="2026-11-16", updated_at="2026-11-16"))
        packing = IsolatedCartonPacking(engine=engine, scope="business_rehearsal", test_database_path=None)
        request = uuid4().hex
        carton = packing.create(owner="owner", label="test", request_id=request)
        assert packing.create(owner="owner", label="test", request_id=request) == carton
        assert packing.list(owner="owner")["scope"] == "business_rehearsal"
        review = packing.review_pack(owner="owner", carton_id=carton["carton_id"], inventory_id="INV-000001")
        with engine.begin() as connection:
            connection.execute(inventory_units.update().values(product_name="Changed"))
        with pytest.raises(ValueError, match="changed"):
            packing.confirm_pack(owner="owner", carton_id=carton["carton_id"], inventory_id="INV-000001",
                request_id=uuid4().hex, review_token=review["review_token"],
                physical_pair_confirmed=True, fit_confirmed=True)
        with engine.connect() as connection:
            assert connection.execute(select(packing_items)).all() == []
    finally:
        engine.dispose()
