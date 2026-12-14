"""Reviewed edits survive restart and feed only the materialized Sales copy."""
from uuid import uuid4
import time

import pytest

from mobile_app.activity import ActivityBrowser
from mobile_app.copied_sheet_retry import CopiedSheetRetry
from mobile_app.preview import isolated_workflows
from mobile_app.server import create_app
from mobile_app.preview_auth import protect_preview
from services.sheets import resolve_sheet_columns
from tests.mobile_app.test_isolated_workflows_preview import make_inventory, purchase


def saved_edit(workflow, inventory_id, changes):
    edits = workflow["inventory_edits"]
    review = edits.review(owner="preview-owner", inventory_id=inventory_id, changes=changes)
    request_id = uuid4().hex
    edits.confirm(owner="preview-owner", inventory_id=inventory_id, changes=changes,
                  request_id=request_id, review_token=review["review_token"])
    return request_id


def test_protected_app_detail_edit_and_undo_share_the_same_test_inventory(monkeypatch, tmp_path):
    inventory = make_inventory(monkeypatch, tmp_path)
    workflow = isolated_workflows(inventory, sheet_path=tmp_path / "sales.json")
    try:
        body = purchase()
        ids, _ = inventory.confirm(body, inventory.review(body)["snapshot"])
        app = create_app(inventory_browser=inventory, inventory_edits=workflow["inventory_edits"],
                         activity_browser=ActivityBrowser(workflow["engine"]))
        protect_preview(app, "123456")
        origin = "https://localhost"
        client = app.test_client()
        with client.session_transaction(base_url=origin) as session:
            session["authenticated_at"] = time.time()
        headers = {"X-Scan-Request": "1", "Origin": origin}
        config = client.get("/api/inventory-edits/config", base_url=origin, headers=headers)
        assert config.status_code == 200 and config.json["enabled"]
        assert client.get("/assets/inventory-edit.mjs", base_url=origin).status_code == 200
        headers["X-CSRF-Token"] = config.json["csrf_token"]
        changes = {"scope": "isolated_test", "inventory_id": ids[0], "changes": {"total_cost": "0.25"}}
        review = client.post("/api/inventory-edits/review", base_url=origin, headers=headers, json=changes)
        assert review.status_code == 200 and review.json["before"]["total_cost"] == "0.13"
        request_id = uuid4().hex
        saved = client.post("/api/inventory-edits/confirm", base_url=origin, headers=headers,
                            json={**changes, "request_id": request_id, "review_token": review.json["review_token"]})
        assert saved.status_code == 200
        detail = client.get(f"/api/stock/{ids[0]}", base_url=origin, headers=headers).json
        assert detail["unit"]["total_cost"] == "0.25"
        undo = client.post("/api/inventory-edits/undo/review", base_url=origin, headers=headers,
                           json={"scope": "isolated_test", "request_id": request_id})
        undone = client.post("/api/inventory-edits/undo/confirm", base_url=origin, headers=headers,
            json={"scope": "isolated_test", "request_id": request_id, "undo_request_id": uuid4().hex,
                  "review_token": undo.json["review_token"]})
        assert undone.status_code == 200
        assert client.get(f"/api/stock/{ids[0]}", base_url=origin, headers=headers).json["unit"]["total_cost"] == "0.13"
        assert "inventory.edit_journal" not in client.get("/api/activity", base_url=origin, headers=headers).text
    finally:
        workflow["engine"].dispose()
        inventory.repository.engine.dispose()


def test_edit_restart_and_reviewed_copied_sheet_retry(monkeypatch, tmp_path):
    inventory = make_inventory(monkeypatch, tmp_path)
    path = tmp_path / "sales.json"
    workflow = isolated_workflows(inventory, sheet_path=path)
    body = purchase()
    ids, _ = inventory.confirm(body, inventory.review(body)["snapshot"])
    before = workflow["sheet"].get_all_values()
    request_id = saved_edit(workflow, ids[0], {"price_paid": "0.20", "total_cost": "0.23", "floor_override": "0.25"})
    assert workflow["sheet"].get_all_values() == before
    workflow["engine"].dispose()
    inventory.repository.engine.dispose()

    restarted = make_inventory(monkeypatch, tmp_path)
    recovered = isolated_workflows(restarted, sheet_path=path)
    try:
        retry = CopiedSheetRetry(engine=restarted.repository.engine, scope="isolated_test",
            test_database_path=restarted.repository.database_path, sheet=recovered["sheet"])
        digest, changes = retry.review_plan(ids[0])
        assert {item["field"] for item in changes} == {"price_paid", "total_cost", "floor_override"}
        assert retry.run_reviewed(ids[0], digest, uuid4().hex)[0].sheet_synced
        after = recovered["sheet"].get_all_values()
        expected = [row[:] for row in before]
        columns = resolve_sheet_columns(expected[0], required=("price_paid", "total_cost", "floor_override"))
        for field, value in {"price_paid": "0.20", "total_cost": "0.23", "floor_override": "0.25"}.items():
            expected[1][columns[field] - 1] = value
        assert after == expected
        assert restarted.repository.get(ids[0]).sheet_sync_status == "synced"
        with pytest.raises(ValueError, match="eligible"):
            retry.review_plan(ids[0])
        edits = recovered["inventory_edits"]
        undo = edits.review_undo(owner="preview-owner", request_id=request_id)
        reversed_edit = edits.confirm_undo(owner="preview-owner", request_id=request_id,
            undo_request_id=uuid4().hex, review_token=undo["review_token"])
        assert reversed_edit["mirror_state"] == "pending"
        digest, changes = retry.review_plan(ids[0])
        assert {item["field"] for item in changes} == {"price_paid", "total_cost", "floor_override"}
        retry.run_reviewed(ids[0], digest, uuid4().hex)
        assert recovered["sheet"].get_all_values() == before
    finally:
        recovered["engine"].dispose()
        restarted.repository.engine.dispose()


def test_undo_after_restart_restores_values_and_hides_private_journal(monkeypatch, tmp_path):
    inventory = make_inventory(monkeypatch, tmp_path)
    path = tmp_path / "sales.json"
    workflow = isolated_workflows(inventory, sheet_path=path)
    body = purchase()
    ids, _ = inventory.confirm(body, inventory.review(body)["snapshot"])
    request_id = saved_edit(workflow, ids[0], {"location": "Changed shelf"})
    workflow["engine"].dispose()
    recovered = isolated_workflows(inventory, sheet_path=path)
    try:
        edits = recovered["inventory_edits"]
        review = edits.review_undo(owner="preview-owner", request_id=request_id)
        edits.confirm_undo(owner="preview-owner", request_id=request_id,
                           undo_request_id=uuid4().hex, review_token=review["review_token"])
        assert inventory.repository.get(ids[0]).location == body["location"]
        assert inventory.repository.get(ids[0]).sheet_sync_status == "synced"
        events = ActivityBrowser(recovered["engine"]).browse(limit=50)["events"]
        assert sum(event["kind"] == "inventory.edited" for event in events) == 2
        assert not any(event["kind"] == "inventory.edit_journal" for event in events)
        assert "source_message_id" not in str(events)
    finally:
        recovered["engine"].dispose()
        inventory.repository.engine.dispose()


def test_pending_edit_rejects_changed_copied_baseline(monkeypatch, tmp_path):
    inventory = make_inventory(monkeypatch, tmp_path)
    path = tmp_path / "sales.json"
    workflow = isolated_workflows(inventory, sheet_path=path)
    try:
        body = purchase()
        ids, _ = inventory.confirm(body, inventory.review(body)["snapshot"])
        saved_edit(workflow, ids[0], {"location": "Changed shelf"})
        workflow["sheet"].batch_update([{"range": "B2", "values": [["unexpected"]]}],
                                       value_input_option="USER_ENTERED")
        with pytest.raises(ValueError, match="conflicts"):
            isolated_workflows(inventory, sheet_path=path)
        retry = CopiedSheetRetry(engine=inventory.repository.engine, scope="isolated_test",
            test_database_path=inventory.repository.database_path, sheet=workflow["sheet"])
        with pytest.raises(ValueError, match="conflicts"):
            retry.review_plan(ids[0])
        with pytest.raises(ValueError, match="isolated"):
            create_app(inventory_mode="business_readonly", inventory_edits=workflow["inventory_edits"])
    finally:
        workflow["engine"].dispose()
        inventory.repository.engine.dispose()


@pytest.mark.parametrize("reverse", [False, True])
def test_lost_copied_sheet_reply_recovers_complete_row_without_rewriting(monkeypatch, tmp_path, reverse):
    inventory = make_inventory(monkeypatch, tmp_path)
    path = tmp_path / "sales.json"
    workflow = isolated_workflows(inventory, sheet_path=path)
    body = purchase()
    ids, _ = inventory.confirm(body, inventory.review(body)["snapshot"])
    request_id = saved_edit(workflow, ids[0], {"location": "New shelf", "total_cost": "0.25"})
    retry = CopiedSheetRetry(engine=inventory.repository.engine, scope="isolated_test",
        test_database_path=inventory.repository.database_path, sheet=workflow["sheet"])
    if reverse:
        digest, _ = retry.review_plan(ids[0])
        retry.run_reviewed(ids[0], digest, uuid4().hex)
        edits = workflow["inventory_edits"]
        review = edits.review_undo(owner="preview-owner", request_id=request_id)
        edits.confirm_undo(owner="preview-owner", request_id=request_id,
            undo_request_id=uuid4().hex, review_token=review["review_token"])
    digest, _ = retry.review_plan(ids[0])
    original_write = workflow["sheet"].batch_update
    def lost_reply(*args, **kwargs):
        original_write(*args, **kwargs)
        raise OSError("Synthetic reply lost after successful copy save")
    with monkeypatch.context() as patch:
        patch.setattr(workflow["sheet"], "batch_update", lost_reply)
        with pytest.raises(OSError):
            retry.run_reviewed(ids[0], digest, uuid4().hex)
    saved_tab = workflow["sheet"].get_all_values()
    assert inventory.repository.get(ids[0]).sheet_sync_status == "pending"
    workflow["engine"].dispose()
    recovered = isolated_workflows(inventory, sheet_path=path)
    try:
        retry = CopiedSheetRetry(engine=inventory.repository.engine, scope="isolated_test",
            test_database_path=inventory.repository.database_path, sheet=recovered["sheet"])
        digest, changes = retry.review_plan(ids[0])
        assert changes == []
        monkeypatch.setattr(recovered["sheet"], "batch_update", lambda *args, **kwargs: pytest.fail("Already saved row must not be rewritten"))
        retry.run_reviewed(ids[0], digest, uuid4().hex)
        assert recovered["sheet"].get_all_values() == saved_tab
        assert inventory.repository.get(ids[0]).sheet_sync_status == "synced"
    finally:
        recovered["engine"].dispose()
        inventory.repository.engine.dispose()


def test_mixed_old_and_new_edited_fields_require_review(monkeypatch, tmp_path):
    inventory = make_inventory(monkeypatch, tmp_path)
    path = tmp_path / "sales.json"
    workflow = isolated_workflows(inventory, sheet_path=path)
    try:
        body = purchase()
        ids, _ = inventory.confirm(body, inventory.review(body)["snapshot"])
        saved_edit(workflow, ids[0], {"location": "New shelf", "total_cost": "0.25"})
        from services.sheets import column_letter
        columns = resolve_sheet_columns(workflow["sheet"].get_all_values()[0], required=("location",))
        workflow["sheet"].batch_update([{"range": f"{column_letter(columns['location'])}2", "values": [["New shelf"]]}],
                                       value_input_option="USER_ENTERED")
        with pytest.raises(ValueError, match="conflicts"):
            isolated_workflows(inventory, sheet_path=path)
        retry = CopiedSheetRetry(engine=inventory.repository.engine, scope="isolated_test",
            test_database_path=inventory.repository.database_path, sheet=workflow["sheet"])
        with pytest.raises(ValueError, match="conflicts"):
            retry.review_plan(ids[0])
    finally:
        workflow["engine"].dispose()
        inventory.repository.engine.dispose()
