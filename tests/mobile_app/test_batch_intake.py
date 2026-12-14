from uuid import uuid4

import pytest
from sqlalchemy import select

from mobile_app.inventory import LocalInventory
from mobile_app.market_search import StockxStyleMarketSearch
from mobile_app.preview import isolated_workflows
from mobile_app.server import create_app
from services.database_tables import inventory_id_sequence, inventory_units, phone_intake_batches
from services.phone_inventory import IntakeConflict, normalize_batch


def batch():
    return {"request_id": str(uuid4()), "location": "Test Store", "retailer": "Test Store",
            "purchase_date": "2026-11-20", "price_paid": "100", "items": [
                {"product_name": "Test Bucks", "style_code": "SYN-001", "size": "11",
                 "item_type": "Footwear", "quantity": 2},
                {"product_name": "Test Lakers", "style_code": "SYN-002", "size": "10.5",
                 "item_type": "Footwear", "quantity": 1, "price_paid": "90", "total_cost": "102.15"},
                {"product_name": "Test Junior", "style_code": "SYN-003", "size": "6Y",
                 "item_type": "Footwear", "quantity": 1},
            ]}


def test_batch_save_and_recovery_keep_scan_order_and_copy_by_id(tmp_path):
    inventory = LocalInventory(tmp_path / "inventory.sqlite")
    workflow = isolated_workflows(inventory, sheet_path=tmp_path / "sales.json")
    sheet = workflow["sheet"]
    app = create_app(inventory=inventory, inventory_browser=inventory, carton_packing=workflow["carton_packing"])
    client = app.test_client()
    headers = {"X-Scan-Request": "1"}
    raw = batch()
    assert client.post("/api/intake/batch/review", json=raw).status_code == 403
    review = client.post("/api/intake/batch/review", json=raw, headers=headers)
    assert review.status_code == 200
    assert review.json["batch_price_paid"] == "390.00"
    assert review.json["batch_total_cost"] == "433.15"
    assert review.json["possible_duplicates"] == []
    confirm = {"purchase": raw, "review_token": review.json["review_token"], "acknowledge_duplicates": False}
    saved = client.post("/api/intake/batch/confirm", json=confirm, headers=headers)
    assert saved.status_code == 201
    ids = ["INV-000001", "INV-000002", "INV-000003", "INV-000004"]
    assert saved.json["inventory_ids"] == ids
    assert all(row["sheet_sync_status"] == "synced" for row in saved.json["sheet"])
    previous_sheet = sheet.get_all_values()
    id_column = previous_sheet[0].index("Inventory ID")
    assert [row[id_column] for row in previous_sheet[1:]] == ids
    assert client.post("/api/intake/batch/confirm", json=confirm, headers=headers).json["inventory_ids"] == ids
    assert sheet.get_all_values() == previous_sheet
    units = inventory.phone_units()
    assert [(r["product_name"], r["size"], r["total_cost"], r["status"]) for r in units] == [
        ("Test Bucks", "11", "113.00", "Inventory"),
        ("Test Bucks", "11", "113.00", "Inventory"),
        ("Test Lakers", "10.5", "102.15", "Inventory"),
        ("Test Junior", "6Y", "105.00", "Inventory"),
    ]
    carton = workflow["carton_packing"].create(owner="preview-owner", label="Batch carton", request_id=uuid4().hex)
    assert {pair["inventory_id"] for pair in workflow["carton_packing"].available_pairs(
        owner="preview-owner", carton_id=carton["carton_id"],
    )["pairs"]} == set(ids)


def test_purchase_source_options_use_shared_ranked_labels_without_loading_inventory(tmp_path, monkeypatch):
    inventory = LocalInventory(tmp_path / "inventory.sqlite")
    monkeypatch.setattr(inventory, "purchase_source_counts", lambda: {" s1 ": 7, "FEED": 1, "Extra Shop": 9})

    def unexpected_inventory_read():
        pytest.fail("Store options should not fetch inventory records")

    app = create_app(inventory=inventory, purchase_sources=lambda: {"S2": 4, "S4": 1})
    client = app.test_client()
    monkeypatch.setattr(inventory, "phone_units", unexpected_inventory_read)
    result = client.get("/api/intake/sources")
    assert result.status_code == 200
    assert result.json == {"purchase_sources": ["S1", "S2", "S3", "Extra Shop", "S4", "S5", "S6", "S7"]}


def test_batch_conflict_and_insert_failure_leave_no_partial_rows(tmp_path, monkeypatch):
    inventory = LocalInventory(tmp_path / "inventory.sqlite")
    repo = inventory.repository
    raw = batch()
    purchase = normalize_batch(raw)
    review = inventory.review(purchase)
    original_insert = repo._insert_new_unit

    def insert(connection, values, *args):
        if values.style_code == "SYN-002":
            raise RuntimeError("synthetic allocation failure")
        return original_insert(connection, values, *args)

    with monkeypatch.context() as patch:
        patch.setattr(repo, "_insert_new_unit", insert)
        with pytest.raises(RuntimeError, match="synthetic allocation failure"):
            inventory.confirm(purchase, review["snapshot"])
    with repo.engine.connect() as connection:
        for table in (inventory_units, inventory_id_sequence, phone_intake_batches):
            assert not connection.execute(select(table)).first()
    ids, created = inventory.confirm(purchase, review["snapshot"])
    assert created and ids[0] == "INV-000001"
    changed = normalize_batch({**raw, "price_paid": "105"})
    with pytest.raises(IntakeConflict, match="different details"):
        inventory.review(changed)
    duplicate = normalize_batch({**raw, "request_id": str(uuid4())})
    review = inventory.review(duplicate)
    assert review["possible_duplicates"] == ids
    with pytest.raises(IntakeConflict, match="additional physical units"):
        inventory.confirm(duplicate, review["snapshot"])


def test_style_review_can_save_different_purchase_details_in_one_batch(tmp_path):
    inventory = LocalInventory(tmp_path / "inventory.sqlite")
    raw = batch()
    first, second, _ = raw["items"]
    items = [
        {**first, "location": "First store", "retailer": "First store", "purchase_date": "2026-11-20", "price_paid": "100"},
        {**second, "location": "Another store", "retailer": "Another store", "purchase_date": "2026-11-22"},
    ]
    mixed = normalize_batch({"request_id": raw["request_id"], "items": items})
    review = inventory.review(mixed)
    ids, created = inventory.confirm(mixed, review["snapshot"])
    assert created and len(ids) == 3
    assert [(unit["location"], unit["purchase_date"], unit["price_paid"]) for unit in inventory.phone_units()] == [
        ("First store", "2026-11-20", "100.00"), ("First store", "2026-11-20", "100.00"),
        ("Another store", "2026-11-22", "90.00"),
    ]


def test_batch_size_choices_match_the_scanned_product_and_skip_ambiguous_sizes(tmp_path):
    product_id, valid, ambiguous_a, ambiguous_b = (str(uuid4()) for _ in range(4))
    calls = []
    variants = [
        {"variantId": valid, "productId": product_id, "variantValue": "11",
         "sizeChart": {"defaultConversion": {"type": "US M"}}},
        {"variantId": ambiguous_a, "variantValue": "12"},
        {"variantId": ambiguous_b, "variantValue": "12"},
        {"variantId": "bad", "variantValue": "13"},
    ]

    class Catalog:
        def lookup(self, gtin):
            calls.append(gtin)
            return {"status": "matched", "product": {"product_id": product_id}}

    def read(path):
        calls.append(path)
        return {"variants": variants}

    app = create_app(inventory=LocalInventory(tmp_path / "inventory.sqlite"), catalog=Catalog(),
                     market_search=StockxStyleMarketSearch(read_json=read))
    client = app.test_client()
    headers = {"X-Scan-Request": "1"}
    url = "/api/intake/batch/sizes"
    body = {"gtin": "0040000000013"}
    assert client.post(url, json={**body, "product_id": product_id}, headers=headers).status_code == 400
    assert not calls
    response = client.post(url, json=body, headers=headers)
    assert response.json == {"product_id": product_id, "sizes": [
        {"variant_id": valid, "size": "11", "size_system": "US M"},
    ]}
    assert calls == [body["gtin"], f"/catalog/products/{product_id}/variants"]
    variants[0]["productId"] = str(uuid4())
    assert client.post(url, json=body, headers=headers).status_code == 503
