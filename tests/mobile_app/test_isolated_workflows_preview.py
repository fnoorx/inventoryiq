from uuid import uuid4

import pytest
from sqlalchemy import create_engine

from mobile_app import inventory as inventory_module
from mobile_app.direct_sales import CopiedSalesSheet
from mobile_app.direct_sale_preview import DirectSaleRequest
from mobile_app.inventory import LocalInventory
from mobile_app.preview import isolated_workflows
from services.phone_inventory import normalize_purchase


def purchase():
    return normalize_purchase({"request_id": str(uuid4()), "product_name": "Test shoe", "style_code": "TEST-1",
        "size": "9W", "item_type": "Footwear", "retailer": "Test", "location": "Test shelf",
        "purchase_date": "2026-11-01", "price_paid": "0.10", "total_cost": "0.13",
        "currency": "CAD", "quantity": 1, "receipt_reference": "test receipt"})


def make_inventory(monkeypatch, tmp_path):
    monkeypatch.setattr(inventory_module, "LOCAL_DATABASE", tmp_path / "phone.db")
    return LocalInventory()


def test_preview_copy_persists_purchase_as_inventory_across_restart(monkeypatch, tmp_path):
    inventory = make_inventory(monkeypatch, tmp_path)
    path = tmp_path / "sales.json"
    workflow = isolated_workflows(inventory, sheet_path=path)
    body = purchase()
    ids, _ = inventory.confirm(body, inventory.review(body)["snapshot"])
    assert inventory.sheet_sync_states(ids)[0]["sheet_sync_status"] == "synced"
    rows = workflow["sheet"].get_all_values()
    assert rows[1][rows[0].index("Status")] == "Inventory"
    workflow["engine"].dispose()
    inventory.repository.engine.dispose()
    restarted = make_inventory(monkeypatch, tmp_path)
    recovered = isolated_workflows(restarted, sheet_path=path)
    assert recovered["sheet"].get_all_values() == rows
    assert restarted.repository.get(ids[0]).status == "Inventory"
    recovered["engine"].dispose()
    restarted.repository.engine.dispose()


def test_missing_corrupt_and_duplicate_copy_fail_closed(monkeypatch, tmp_path):
    inventory = make_inventory(monkeypatch, tmp_path)
    path = tmp_path / "sales.json"
    workflow = isolated_workflows(inventory, sheet_path=path)
    body = purchase()
    inventory.confirm(body, inventory.review(body)["snapshot"])
    workflow["engine"].dispose()
    # Use a different missing path; do not remove the original test copy.
    with pytest.raises(ValueError, match="missing"):
        isolated_workflows(inventory, sheet_path=tmp_path / "missing.json")
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("[", encoding="utf-8")
    with pytest.raises(ValueError):
        isolated_workflows(inventory, sheet_path=corrupt)
    duplicate = tmp_path / "duplicate.json"
    import json
    rows = workflow["sheet"].get_all_values()
    duplicate.write_text(json.dumps(rows + [rows[1]]), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        isolated_workflows(inventory, sheet_path=duplicate)
    inventory.repository.engine.dispose()


def test_ambiguous_atomic_replace_recovers_by_inventory_id(monkeypatch, tmp_path):
    import mobile_app.direct_sales as direct_sales
    inventory = make_inventory(monkeypatch, tmp_path)
    path = tmp_path / "sales.json"
    workflow = isolated_workflows(inventory, sheet_path=path)
    replace = direct_sales.os.replace
    def ambiguous(source, destination):
        replace(source, destination)
        raise OSError("lost reply")
    monkeypatch.setattr(direct_sales.os, "replace", ambiguous)
    body = purchase()
    ids, _ = inventory.confirm(body, inventory.review(body)["snapshot"])
    assert inventory.sheet_sync_states(ids)[0]["sheet_sync_status"] == "retry_pending"
    monkeypatch.setattr(direct_sales.os, "replace", replace)
    workflow["engine"].dispose()
    inventory.repository.engine.dispose()
    restarted = make_inventory(monkeypatch, tmp_path)
    recovered = isolated_workflows(restarted, sheet_path=path)
    assert restarted.confirm(body, "stale")[0] == ids
    assert restarted.sheet_sync_states(ids)[0]["sheet_sync_status"] == "synced"
    assert len(recovered["sheet"].get_all_values()) == 2
    recovered["engine"].dispose()
    restarted.repository.engine.dispose()


def test_sale_awaiting_net_survives_preview_restart_without_sheet_sale(monkeypatch, tmp_path):
    inventory = make_inventory(monkeypatch, tmp_path)
    path = tmp_path / "sales.json"
    workflow = isolated_workflows(inventory, sheet_path=path)
    body = purchase()
    ids, _ = inventory.confirm(body, inventory.review(body)["snapshot"])
    sale = DirectSaleRequest(ids[0], "2026-11-15T14:30:00-05:00", "1.00", net_received=None)
    reviewed = workflow["direct_sales"].review(owner="preview-owner", sale=sale)
    saved = workflow["direct_sales"].confirm(owner="preview-owner", sale=sale,
        request_id=uuid4().hex, review_token=reviewed["review_token"])
    assert saved["mirror_state"] == "awaiting_net"
    assert workflow["sheet"].get_all_values()[1][workflow["sheet"].get_all_values()[0].index("Status")] == "Inventory"
    workflow["engine"].dispose()
    inventory.repository.engine.dispose()

    restarted = make_inventory(monkeypatch, tmp_path)
    recovered = isolated_workflows(restarted, sheet_path=path)
    net_review = recovered["direct_sales"].review_net(
        owner="preview-owner", inventory_id=ids[0], net_received="0.80")
    assert net_review["net_received"] == "0.80"
    recovered["engine"].dispose()
    restarted.repository.engine.dispose()


def test_sale_awaiting_net_rejects_changed_copied_sale_fields(monkeypatch, tmp_path):
    inventory = make_inventory(monkeypatch, tmp_path)
    path = tmp_path / "sales.json"
    workflow = isolated_workflows(inventory, sheet_path=path)
    body = purchase()
    ids, _ = inventory.confirm(body, inventory.review(body)["snapshot"])
    sale = DirectSaleRequest(ids[0], "2026-11-15T14:30:00-05:00", "1.00", net_received=None)
    reviewed = workflow["direct_sales"].review(owner="preview-owner", sale=sale)
    workflow["direct_sales"].confirm(owner="preview-owner", sale=sale,
        request_id=uuid4().hex, review_token=reviewed["review_token"])
    columns = workflow["sheet"].get_all_values()[0]
    workflow["sheet"].batch_update([{"range": f"{chr(65 + columns.index('Platform'))}2",
        "values": [["Changed"]]}], value_input_option="USER_ENTERED")
    workflow["engine"].dispose()
    inventory.repository.engine.dispose()
    with pytest.raises(ValueError, match="Held test sale conflicts"):
        isolated_workflows(make_inventory(monkeypatch, tmp_path), sheet_path=path)
