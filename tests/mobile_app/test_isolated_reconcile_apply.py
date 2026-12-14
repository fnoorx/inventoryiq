import json
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import update

from mobile_app.direct_sales import CopiedSalesSheet
from mobile_app.isolated_reconcile_apply import IsolatedReconcileApply
from services.database_tables import inventory_units
from services.inventory_repository import InventoryRepository, InventoryUnitInput

HEADERS = ["Inventory ID", "Location", "Purchase Date", "Status", "Item Type", "Style Code",
           "Product Name", "Size", "Price Paid", "Total Cost", "Floor Override"]
ID = "INV-000001"


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "test.sqlite"
    repo = InventoryRepository(path)
    repo.create_unit(InventoryUnitInput(location="Test", purchase_date="11/01/2026",
        item_type="Footwear", product_name="Synthetic", style_code="TEST-01", size="9",
        status="Inventory", price_paid=Decimal("10"), total_cost=Decimal("11.30")))
    sheet = CopiedSalesSheet([HEADERS[:], [ID, "Test", "11/01/2026", "Inventory",
        "Footwear", "TEST-01", "Synthetic", "9", "10.00", "12.00", ""]])
    controller = IsolatedReconcileApply(engine=repo.engine, scope="isolated_test",
        test_database_path=path, sheet=sheet)
    yield repo, sheet, controller
    repo.engine.dispose()


def test_review_apply_snapshot_audit_idempotency_and_clean_second_preview(setup):
    repo, sheet, controller = setup
    review = controller.review(owner="tester")
    assert review["eligible"] and review["changes"] == [{"inventory_id": ID,
        "field": "total_cost", "old_value": "11.30", "new_value": "12.00"}]
    request_id = uuid4().hex
    result = controller.confirm(owner="tester", request_id=request_id, review_token=review["review_token"])
    assert result["second_preview_noop"] and repo.get(ID).total_cost == Decimal("12.00")
    snapshot = json.loads((controller.snapshots / f"{request_id}.json").read_text())
    assert snapshot["before"]["sheet"] == snapshot["after"]["sheet"] == sheet.get_all_values()
    assert snapshot["before"]["inventory"][0]["total_cost"] == 11.3
    assert snapshot["after"]["inventory"][0]["total_cost"] == 12.0
    assert repo.list_audit()[-1]["old_value"] == "11.30"
    assert controller.confirm(owner="tester", request_id=request_id, review_token="ignored")["status"] == "succeeded"
    assert not controller.review(owner="tester")["changes"]


@pytest.mark.parametrize("changed", ["sheet", "database"])
def test_changed_snapshot_refuses_apply(setup, changed):
    repo, sheet, controller = setup
    review = controller.review(owner="tester")
    if changed == "sheet":
        sheet._rows[0].append("extra")
    else:
        with repo.engine.begin() as connection:
            connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ID).values(location="Elsewhere"))
    with pytest.raises(ValueError, match="changed"):
        controller.confirm(owner="tester", request_id=uuid4().hex, review_token=review["review_token"])
    assert repo.get(ID).total_cost == Decimal("11.30")


def test_uncertain_values_hold_every_change(setup):
    repo, sheet, controller = setup
    sheet._rows[1][8] = "N/A"
    review = controller.review(owner="tester")
    assert not review["eligible"] and review["review_token"] is None
    assert repo.get(ID).total_cost == Decimal("11.30")


def test_only_explicit_isolated_configuration(setup, tmp_path):
    repo, sheet, _ = setup
    with pytest.raises(ValueError):
        IsolatedReconcileApply(engine=repo.engine, scope="business", test_database_path=repo.database_path, sheet=sheet)
    with pytest.raises(ValueError):
        IsolatedReconcileApply(engine=repo.engine, scope="isolated_test", test_database_path=repo.database_path, sheet=object())



def test_failed_after_check_rolls_back_inventory_and_audit(setup, monkeypatch):
    repo, _, controller = setup
    review = controller.review(owner="tester")
    original = controller._plan
    calls = 0
    def force_remaining(snapshot):
        nonlocal calls
        calls += 1
        result, changes, issues = original(snapshot)
        if calls == 2:
            changes = {ID: [object()]}
        return result, changes, issues
    monkeypatch.setattr(controller, "_plan", force_remaining)
    with pytest.raises(ValueError, match="Second reconcile"):
        controller.confirm(owner="tester", request_id=uuid4().hex, review_token=review["review_token"])
    assert repo.get(ID).total_cost == Decimal("11.30")
    assert repo.list_audit() == []


def test_review_is_owner_bound_and_request_replay_is_owner_bound(setup):
    repo, _, controller = setup
    review = controller.review(owner="tester")
    request_id = uuid4().hex
    with pytest.raises(ValueError, match="review again"):
        controller.confirm(owner="other", request_id=request_id, review_token=review["review_token"])
    assert repo.get(ID).total_cost == Decimal("11.30")
    controller.confirm(owner="tester", request_id=request_id, review_token=review["review_token"])
    with pytest.raises(ValueError, match="another"):
        controller.confirm(owner="other", request_id=request_id, review_token="ignored")


def test_http_review_confirm_recovery_and_origin_csrf(setup):
    import time
    from flask import Flask
    from mobile_app.isolated_reconcile_apply import register_reconcile_apply
    repo, _, controller = setup
    app = Flask(__name__)
    app.secret_key = "test-only"
    register_reconcile_apply(app, controller=controller)
    client = app.test_client()
    base = "https://localhost"
    headers = {"X-Scan-Request": "1", "Origin": base}
    assert client.get("/api/operations/reconcile-apply/config", base_url=base, headers=headers).status_code == 401
    with client.session_transaction(base_url=base) as session:
        session["authenticated_at"] = time.time()
    config = client.get("/api/operations/reconcile-apply/config", base_url=base, headers=headers).get_json()
    assert config["enabled"] is True
    body = {"scope": "isolated_test"}
    url = "/api/operations/reconcile-apply/review"
    assert client.post(url, base_url=base, headers=headers, json=body).status_code == 403
    headers["X-CSRF-Token"] = config["csrf_token"]
    assert client.post(url, base_url=base, headers={**headers, "Origin": "https://evil.test"}, json=body).status_code == 403
    assert client.post(url, base_url="http://localhost", headers=headers, json=body).status_code == 403
    assert client.post(url, base_url=base, headers={**headers, "Sec-Fetch-Site": "cross-site"}, json=body).status_code == 403
    assert client.post(url, base_url=base, headers={k: v for k, v in headers.items() if k != "Origin"}, json=body).status_code == 403
    review = client.post(url, base_url=base, headers=headers, json=body).get_json()
    request_id = uuid4().hex
    confirm = {**body, "request_id": request_id, "review_token": review["review_token"]}
    response = client.post("/api/operations/reconcile-apply/confirm", base_url=base, headers=headers, json=confirm)
    assert response.status_code == 200 and response.get_json()["second_preview_noop"]
    status = client.get(f"/api/operations/reconcile-apply/{request_id}", base_url=base, headers=headers)
    assert status.get_json() == {"request_id": request_id, "status": "succeeded"}
    assert repo.get(ID).total_cost == Decimal("12.00")


def test_http_disabled_in_business_mode_and_rejects_injection(setup):
    import time
    from flask import Flask
    from mobile_app.isolated_reconcile_apply import register_reconcile_apply
    _, _, controller = setup
    app = Flask(__name__)
    app.secret_key = "test-only"
    with pytest.raises(ValueError):
        register_reconcile_apply(app, controller=controller, inventory_mode="business")
    register_reconcile_apply(app, inventory_mode="business")
    client = app.test_client()
    with client.session_transaction(base_url="https://localhost") as session:
        session["authenticated_at"] = time.time()
    response = client.get("/api/operations/reconcile-apply/config", base_url="https://localhost", headers={"X-Scan-Request": "1"})
    assert response.get_json() == {"enabled": False}


def test_status_survives_controller_restart(setup):
    repo, sheet, controller = setup
    review = controller.review(owner="tester")
    request_id = uuid4().hex
    controller.confirm(owner="tester", request_id=request_id, review_token=review["review_token"])
    restarted = IsolatedReconcileApply(engine=repo.engine, scope="isolated_test",
        test_database_path=repo.database_path, sheet=sheet)
    assert restarted.status(owner="tester", request_id=request_id) == {"request_id": request_id, "status": "succeeded"}
    assert restarted.status(owner="other", request_id=request_id) is None
