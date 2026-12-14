"""Protected Delete and Restore requests use the isolated workflow controller."""

from uuid import uuid4

from mobile_app.preview import isolated_workflows
from mobile_app.preview_auth import protect_preview
from mobile_app.server import create_app
from tests.mobile_app.test_isolated_workflows_preview import make_inventory, purchase


def test_protected_delete_and_restore_routes_save_and_recover(monkeypatch, tmp_path, preview_workflow_headers):
    inventory = make_inventory(monkeypatch, tmp_path)
    workflow = isolated_workflows(inventory, sheet_path=tmp_path / "sales.json")
    try:
        body = purchase()
        ids, _ = inventory.confirm(body, inventory.review(body)["snapshot"])
        app = create_app(inventory_browser=inventory, inventory_lifecycle=workflow["inventory_lifecycle"])
        protect_preview(app, "123456")
        origin = "https://localhost"
        client = app.test_client()
        assert client.get("/api/inventory-lifecycle/config", base_url=origin).status_code == 401
        headers = preview_workflow_headers(client, "inventory-lifecycle", origin)
        assert client.get("/assets/inventory-lifecycle.mjs", base_url=origin).status_code == 200
        for operation in ("delete", "restore"):
            body = {"scope": "isolated_test", "inventory_id": ids[0], "operation": operation}
            review = client.post("/api/inventory-lifecycle/review", base_url=origin, headers=headers, json=body)
            assert review.status_code == 200
            request_id = uuid4().hex
            saved = client.post("/api/inventory-lifecycle/confirm", base_url=origin, headers=headers,
                json={**body, "request_id": request_id, "review_token": review.json["review_token"]})
            assert saved.status_code == 200 and saved.json["mirror_state"] == "synced"
            assert client.get(f"/api/inventory-lifecycle/requests/{request_id}", base_url=origin,
                              headers=headers).json == saved.json
    finally:
        workflow["engine"].dispose()
        inventory.repository.engine.dispose()
