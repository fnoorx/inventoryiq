import json
import os
from uuid import uuid4

import pytest
from sqlalchemy import MetaData, create_engine, make_url, select
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateTable

from mobile_app.direct_sales import CopiedSalesSheet
from mobile_app.postgres_copied_purchase import PostgresCopiedPurchase
from services.database_tables import inventory_id_sequence, inventory_units, phone_intake_batches

URL = os.getenv("TEST_POSTGRES_DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(not URL, reason="local TEST_POSTGRES_DATABASE_URL is not configured")
HEADERS = ["Inventory ID", "Location", "Purchase Date", "Status", "Item Type", "Style Code",
           "Product Name", "Size", "Price Paid", "Total Cost", "Receipt Reference"]


@pytest.fixture
def rehearsal():
    parsed = make_url(URL)
    if (parsed.get_backend_name() != "postgresql" or parsed.host != "127.0.0.1"
            or parsed.port != 5432 or parsed.username != "inventoryiq"
            or parsed.password != "local-development-only"
            or not (parsed.database or "").startswith("inventoryiq")):
        pytest.fail("Use a disposable local inventoryiq PostgreSQL database.")
    engine = create_engine(URL, poolclass=StaticPool)
    metadata = MetaData()
    with engine.begin() as connection:
        for table in (inventory_id_sequence, inventory_units, phone_intake_batches):
            temporary = table.to_metadata(metadata)
            temporary._prefixes.append("TEMPORARY")
            connection.execute(CreateTable(temporary))
    sheet = CopiedSalesSheet([HEADERS[:]])
    tabs = {"Sales by Other": [["Style", "Size"]], "ITEMS ON HOLD": [["Style"]]}
    service = PostgresCopiedPurchase(engine=engine, sheet=sheet, other_tabs=tabs,
                                    scope="isolated_test", enabled=True)
    yield engine, sheet, tabs, service
    engine.dispose()


def purchase():
    return {"request_id": str(uuid4()), "product_name": "Synthetic", "style_code": "AA-01", "size": "9W",
        "item_type": "Footwear", "retailer": "Test", "location": "Test", "purchase_date": "2026-11-14",
        "currency": "CAD", "quantity": 2, "price_paid": "0.10", "total_cost": "0.13",
        "receipt_reference": "000123"}


def test_database_first_exact_receipt_and_lost_response(rehearsal):
    engine, sheet, _, service = rehearsal
    body = purchase()
    review = service.review(body)
    result = service.confirm(body, review.digest)
    assert result["created"] and result["mirror"] == ["synced", "synced"]
    assert [row[0] for row in sheet.get_all_values()[1:]] == result["inventory_ids"]
    assert all(row[8:11] == ["0.10", "0.13", "000123"] for row in sheet.get_all_values()[1:])
    with engine.connect() as connection:
        receipt = connection.execute(select(phone_intake_batches)).mappings().one()
        assert json.loads(receipt["payload_json"])["price_paid"] == "0.10"
        assert json.loads(receipt["payload_json"])["total_cost"] == "0.13"
    repeat = service.confirm(body, review.digest)
    assert not repeat["created"] and repeat["inventory_ids"] == result["inventory_ids"]
    assert len(sheet.get_all_values()) == 3


def test_ambiguous_append_stays_pending_and_is_not_replayed(rehearsal, monkeypatch):
    engine, sheet, _, service = rehearsal
    body = purchase()
    review = service.review(body)
    original = sheet.append_copied_row
    def uncertain(row):
        original(row)
        raise RuntimeError("lost reply")
    monkeypatch.setattr(sheet, "append_copied_row", uncertain)
    result = service.confirm(body, review.digest)
    assert result["mirror"] == ["needs_review"]
    with engine.connect() as connection:
        statuses = connection.execute(select(inventory_units.c.sheet_sync_status).order_by(
            inventory_units.c.inventory_id)).scalars().all()
    assert statuses == ["retry_pending", "pending"]
    assert not service.confirm(body, review.digest)["created"]
    assert len(sheet.get_all_values()) == 2


def test_historical_or_changed_evidence_blocks_before_insert(rehearsal):
    engine, _, tabs, service = rehearsal
    body = purchase()
    review = service.review(body)
    tabs["ITEMS ON HOLD"].append(["unresolved"])
    with pytest.raises(ValueError, match="changed"):
        service.confirm(body, review.digest)
    review = service.review(body)
    with pytest.raises(ValueError, match="ID-less"):
        service.confirm(body, review.digest)
    with engine.connect() as connection:
        assert connection.execute(select(inventory_units)).all() == []


def test_writer_requires_explicit_gate_and_temporary_tables(rehearsal):
    engine, sheet, tabs, _ = rehearsal
    with pytest.raises(ValueError, match="explicitly enabled"):
        PostgresCopiedPurchase(engine=engine, sheet=sheet, other_tabs=tabs, scope="isolated_test")
    with pytest.raises(ValueError, match="explicitly enabled"):
        PostgresCopiedPurchase(engine=engine, sheet=object(), other_tabs=tabs,
                               scope="isolated_test", enabled=True)


def test_inventory_duplicate_requires_explicit_acknowledgement(rehearsal):
    engine, _, _, service = rehearsal
    first = purchase()
    service.confirm(first, service.review(first).digest)
    second = purchase()
    review = service.review(second)
    assert len(review.possible_inventory_ids) == 2
    with pytest.raises(ValueError, match="possible existing"):
        service.confirm(second, review.digest)
    result = service.confirm(second, review.digest, acknowledge_duplicates=True)
    assert result["created"] and len(result["inventory_ids"]) == 2
    with engine.connect() as connection:
        assert len(connection.execute(select(inventory_units)).all()) == 4
