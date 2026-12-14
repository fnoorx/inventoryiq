from decimal import Decimal
from uuid import uuid4
import pytest
from sqlalchemy import create_engine, select, update
from mobile_app.cartons import IsolatedCartonPacking
from mobile_app.shipping_preview import ShippingRequest
from mobile_app.shipments import IsolatedShipments
from services.database_tables import app_sales, app_sale_items, app_shipments, inventory_units, packing_cartons
from services.inventory_repository import InventoryRepository, InventoryUnitInput

OWNER = "preview-owner"

@pytest.fixture
def workflow(tmp_path):
    path = tmp_path / "shipment.sqlite"
    repo = InventoryRepository(path)
    unit, _ = repo.create_unit(InventoryUnitInput(location="TEST", purchase_date="11/15/2026",
        item_type="Footwear", product_name="Synthetic", style_code="TEST-001", size="9",
        price_paid=Decimal("10.00"), total_cost=Decimal("11.00"), status="Inventory"))
    repo.engine.dispose()
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    packing = IsolatedCartonPacking(engine=engine, scope="isolated_test", test_database_path=path)
    carton = packing.create(owner=OWNER, label="A", request_id=uuid4().hex)["carton_id"]
    review = packing.review_pack(owner=OWNER, carton_id=carton, inventory_id=unit.inventory_id)
    packing.confirm_pack(owner=OWNER, carton_id=carton, inventory_id=unit.inventory_id,
        request_id=uuid4().hex, review_token=review["review_token"], physical_pair_confirmed=True, fit_confirmed=True)
    review = packing.review_seal(owner=OWNER, carton_id=carton)
    packing.confirm_seal(owner=OWNER, carton_id=carton, request_id=uuid4().hex,
        review_token=review["review_token"], physical_contents_confirmed=True, fit_confirmed=True)
    sale_id = uuid4().hex
    with engine.begin() as c:
        c.execute(update(inventory_units).where(inventory_units.c.inventory_id == unit.inventory_id).values(status="Sold"))
        c.execute(app_sales.insert().values(sale_id=sale_id, request_id=uuid4().hex, owner=OWNER,
            channel="direct", state="sold", sold_at="2026-11-15", item_price="20.00",
            mirror_state="awaiting_net", review_fingerprint="x", old_values_json="{}", created_at="2026-11-15"))
        c.execute(app_sale_items.insert().values(sale_id=sale_id, inventory_id=unit.inventory_id))
    ctrl = IsolatedShipments(engine=engine, scope="isolated_test", test_database_path=path)
    request = ShippingRequest(unit.inventory_id, sale_id, carton, "labelled", "Test Carrier", None, "TEST-1234")
    yield engine, ctrl, request
    engine.dispose()


def test_review_confirm_idempotent_and_blocks_duplicate(workflow):
    engine, ctrl, shipment = workflow
    review = ctrl.review(owner=OWNER, shipment=shipment)
    request_id = uuid4().hex
    saved = ctrl.confirm(owner=OWNER, shipment=shipment, request_id=request_id, review_token=review["review_token"])
    assert ctrl.confirm(owner=OWNER, shipment=shipment, request_id=request_id, review_token="expired") == saved
    assert ctrl.get_by_request_id(owner=OWNER, request_id=request_id) == saved
    assert ctrl.get_by_request_id(owner="other", request_id=request_id) is None
    with pytest.raises(ValueError, match="active_shipment_exists"):
        ctrl.review(owner=OWNER, shipment=shipment)
    with engine.connect() as c:
        assert len(c.execute(select(app_shipments)).all()) == 1


def test_stale_forged_and_invalid_tracking_are_rejected(workflow):
    engine, ctrl, shipment = workflow
    review = ctrl.review(owner=OWNER, shipment=shipment)
    with pytest.raises(ValueError, match="Review"):
        ctrl.confirm(owner=OWNER, shipment=shipment, request_id=uuid4().hex, review_token="forged")
    with engine.begin() as c:
        c.execute(update(inventory_units).where(inventory_units.c.inventory_id == shipment.inventory_id).values(status="Inventory"))
    with pytest.raises(ValueError, match="unit_not_sold"):
        ctrl.confirm(owner=OWNER, shipment=shipment, request_id=uuid4().hex, review_token=review["review_token"])
    with engine.connect() as c:
        assert c.execute(select(app_shipments)).all() == []


def test_shipment_schema_is_additive_and_idempotent(tmp_path):
    import sqlite3
    from services.database_schema import CURRENT_SCHEMA_VERSION, ensure_database_schema
    path = tmp_path / "upgrade.sqlite"
    ensure_database_schema(path)
    with sqlite3.connect(path) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert c.execute("SELECT count(*) FROM app_shipments").fetchone()[0] == 0
        sql = c.execute("SELECT sql FROM sqlite_master WHERE name='app_shipments_one_active_unit_idx'").fetchone()[0]
        assert "UNIQUE INDEX" in sql and "state != 'failed'" in sql
    ensure_database_schema(path)
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT count(*) FROM app_shipments").fetchone()[0] == 0


def test_routes_protect_sale_context_and_save_reviewed_shipment_changes(workflow, preview_workflow_headers):
    from flask import Flask
    from dataclasses import asdict
    from mobile_app.shipment_routes import register_shipments
    _, ctrl, shipment = workflow
    app = Flask(__name__)
    app.secret_key = "test-only"
    register_shipments(app, controller=ctrl)
    client = app.test_client()
    base = "https://test.example"
    sale_path = f"/api/shipments/sales/{shipment.sale_id}"
    assert client.get(sale_path, base_url=base, headers={"X-Scan-Request": "1"}).status_code == 401
    headers = preview_workflow_headers(client, "shipments", base)
    sale = client.get(sale_path, base_url=base, headers=headers).get_json()
    assert sale["product"]["inventory_id"] == shipment.inventory_id
    assert sale["carton"] == {"carton_id": shipment.carton_id, "label": "A"}
    assert sale["blocked"] is None and sale["shipment_id"] is None
    body = {"scope": "isolated_test", "shipment": asdict(shipment)}
    review = client.post("/api/shipments/review", base_url=base, headers=headers, json=body)
    assert review.status_code == 200
    saved = client.post("/api/shipments/confirm", base_url=base, headers=headers, json={**body,
        "request_id": uuid4().hex, "review_token": review.get_json()["review_token"]})
    assert saved.status_code == 201
    saved_id = saved.get_json()["shipment_id"]
    assert client.get(sale_path, base_url=base, headers=headers).get_json()["shipment_id"] == saved_id
    [found] = client.get("/api/shipments?query=" + shipment.sale_id, base_url=base, headers=headers).get_json()["shipments"]
    assert found["shipment_id"] == saved_id and found["sale_shipment"] == asdict(shipment)

    change = {**body, "shipment": {**body["shipment"], "tracking": "TEST-NEW"},
              "field": "tracking", "expected_value": shipment.tracking}
    update_url = f"/api/shipments/{saved_id}/update/"
    reviewed = client.post(update_url + "review", base_url=base, headers=headers, json=change)
    assert reviewed.status_code == 200
    assert reviewed.get_json()["old"]["tracking"] == shipment.tracking
    stale_sibling = {**change, "shipment": {**change["shipment"], "carrier": "Wrong carrier"}}
    assert client.post(update_url + "review", base_url=base, headers=headers, json=stale_sibling).status_code == 409
    stale_field = {**change, "expected_value": "OLD-UNKNOWN"}
    assert client.post(update_url + "review", base_url=base, headers=headers, json=stale_field).status_code == 409
    updated = client.post(update_url + "confirm", base_url=base, headers=headers, json={
        "scope": "isolated_test", "shipment": change["shipment"], "request_id": uuid4().hex,
        "review_token": reviewed.get_json()["review_token"],
    })
    assert updated.status_code == 201
    assert updated.get_json()["new"] == change["shipment"]


def test_sale_context_requires_an_owned_sealed_carton_and_active_sale(workflow):
    engine, ctrl, shipment = workflow
    assert ctrl.sale_context(owner="other", sale_id=shipment.sale_id) is None
    assert ctrl.sale_context(owner=OWNER, sale_id=uuid4().hex) is None
    with engine.begin() as connection:
        connection.execute(update(packing_cartons).values(state="open"))
    assert "sealed" in ctrl.sale_context(owner=OWNER, sale_id=shipment.sale_id)["blocked"]
    with engine.begin() as connection:
        connection.execute(update(packing_cartons).values(state="sealed"))
        connection.execute(update(app_sale_items).values(released_at="2026-11-26"))
    assert "no longer active" in ctrl.sale_context(owner=OWNER, sale_id=shipment.sale_id)["blocked"]
    with pytest.raises(ValueError, match="sale_link_ambiguous"):
        ctrl.review(owner=OWNER, shipment=shipment)
    with engine.connect() as connection:
        assert connection.execute(select(app_shipments)).all() == []


def test_shipment_update_reviews_old_values_and_retry(workflow):
    from dataclasses import replace
    engine, ctrl, request = workflow
    ready = replace(request, state="ready", carrier=None, tracking=None)
    initial = ctrl.review(owner=OWNER, shipment=ready)
    saved = ctrl.confirm(owner=OWNER, shipment=ready, request_id=uuid4().hex, review_token=initial["review_token"])
    update_request = replace(ready, state="labelled", carrier="Test Carrier", tracking="TEST-1234")
    reviewed = ctrl.review_update(owner=OWNER, shipment_id=saved["shipment_id"], shipment=update_request)
    assert reviewed["old"]["state"] == "ready" and reviewed["old"]["tracking"] is None
    request_id = uuid4().hex
    updated = ctrl.confirm_update(owner=OWNER, shipment_id=saved["shipment_id"], shipment=update_request,
                                  request_id=request_id, review_token=reviewed["review_token"])
    assert ctrl.confirm_update(owner=OWNER, shipment_id=saved["shipment_id"], shipment=update_request,
                               request_id=request_id, review_token="expired") == updated
    assert ctrl.get_update_request(owner=OWNER, request_id=request_id) == updated
    assert ctrl.get_update_request(owner="other", request_id=request_id) is None
    with engine.connect() as c:
        row = c.execute(select(app_shipments)).mappings().one()
        assert row["state"] == "labelled" and row["tracking"] == "TEST-1234"
    handoff = replace(update_request, state="handed_to_carrier")
    reviewed = ctrl.review_update(owner=OWNER, shipment_id=saved["shipment_id"], shipment=handoff)
    ctrl.confirm_update(owner=OWNER, shipment_id=saved["shipment_id"], shipment=handoff,
                        request_id=uuid4().hex, review_token=reviewed["review_token"])
    with pytest.raises(ValueError, match="progress"):
        ctrl.review_update(owner=OWNER, shipment_id=saved["shipment_id"], shipment=replace(handoff, state="delivered"))


def test_shipment_update_rejects_stale_and_changed_links(workflow):
    from dataclasses import replace
    engine, ctrl, request = workflow
    reviewed = ctrl.review(owner=OWNER, shipment=request)
    saved = ctrl.confirm(owner=OWNER, shipment=request, request_id=uuid4().hex, review_token=reviewed["review_token"])
    update_request = replace(request, state="handed_to_carrier")
    reviewed = ctrl.review_update(owner=OWNER, shipment_id=saved["shipment_id"], shipment=update_request)
    with engine.begin() as c:
        c.execute(update(inventory_units).where(inventory_units.c.inventory_id == request.inventory_id).values(product_name="Changed"))
    with pytest.raises(ValueError, match="changed"):
        ctrl.confirm_update(owner=OWNER, shipment_id=saved["shipment_id"], shipment=update_request,
                            request_id=uuid4().hex, review_token=reviewed["review_token"])
    with pytest.raises(ValueError, match="links"):
        ctrl.review_update(owner=OWNER, shipment_id=saved["shipment_id"], shipment=replace(request, sale_id=uuid4().hex))


def test_create_replay_after_updates_and_update_replay_after_later_update(workflow):
    from dataclasses import replace
    engine, ctrl, request = workflow
    ready = replace(request, state="ready", carrier=None, tracking=None)
    first_review = ctrl.review(owner=OWNER, shipment=ready)
    create_id = uuid4().hex
    saved = ctrl.confirm(owner=OWNER, shipment=ready, request_id=create_id, review_token=first_review["review_token"])
    labelled = replace(ready, state="labelled", carrier="Test Carrier", tracking="TEST-1234")
    review = ctrl.review_update(owner=OWNER, shipment_id=saved["shipment_id"], shipment=labelled)
    update_id = uuid4().hex
    first_update = ctrl.confirm_update(owner=OWNER, shipment_id=saved["shipment_id"], shipment=labelled,
                                       request_id=update_id, review_token=review["review_token"])
    handoff = replace(labelled, state="handed_to_carrier")
    review = ctrl.review_update(owner=OWNER, shipment_id=saved["shipment_id"], shipment=handoff)
    ctrl.confirm_update(owner=OWNER, shipment_id=saved["shipment_id"], shipment=handoff,
                        request_id=uuid4().hex, review_token=review["review_token"])
    recovered = ctrl.confirm(owner=OWNER, shipment=ready, request_id=create_id, review_token="expired")
    assert recovered["shipment_id"] == saved["shipment_id"]
    assert recovered["state"] == "handed_to_carrier" and recovered["tracking"] == "TEST-1234"
    assert ctrl.confirm_update(owner=OWNER, shipment_id=saved["shipment_id"], shipment=labelled,
                               request_id=update_id, review_token="expired") == first_update
    with pytest.raises(ValueError, match="another shipment"):
        ctrl.confirm(owner=OWNER, shipment=handoff, request_id=create_id, review_token="expired")
    with pytest.raises(ValueError, match="another shipment update"):
        ctrl.confirm_update(owner=OWNER, shipment_id=saved["shipment_id"], shipment=handoff,
                            request_id=update_id, review_token="expired")
    with engine.connect() as connection:
        assert len(connection.execute(select(app_shipments)).all()) == 1
