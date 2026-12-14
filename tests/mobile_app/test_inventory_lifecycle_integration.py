"""Delete/Restore stays coherent across routes, restart and copied Sheet recovery."""
from uuid import uuid4

import pytest
from sqlalchemy import select

from mobile_app.activity import ActivityBrowser
from mobile_app.preview import isolated_workflows
from services.database_tables import inventory_audit
from services.inventory_reconcile import compute_reconcile
from tests.mobile_app.test_isolated_workflows_preview import make_inventory, purchase


def act(service, ident, operation):
    review = service.review(owner="preview-owner", inventory_id=ident, operation=operation)
    request_id = uuid4().hex
    result = service.confirm(owner="preview-owner", inventory_id=ident, operation=operation,
        request_id=request_id, review_token=review["review_token"])
    return request_id, result


def test_delete_restore_restart_retains_id_audit_and_copied_row(monkeypatch, tmp_path):
    inventory = make_inventory(monkeypatch, tmp_path)
    path = tmp_path / "sales.json"
    workflow = isolated_workflows(inventory, sheet_path=path)
    body = purchase()
    ids, _ = inventory.confirm(body, inventory.review(body)["snapshot"])
    original = workflow["sheet"].get_all_values()
    _, deleted = act(workflow["inventory_lifecycle"], ids[0], "delete")
    assert deleted["mirror_state"] == "synced"
    assert inventory.browse(view="active")["matched"] == 0
    assert inventory.browse(status="Deleted")["units"][0]["inventory_id"] == ids[0]
    workflow["engine"].dispose()
    recovered = isolated_workflows(inventory, sheet_path=path)
    try:
        with inventory.repository.engine.connect() as connection:
            assert connection.scalar(select(inventory_audit.c.audit_id).where(
                inventory_audit.c.inventory_id == ids[0]).limit(1))
        # Reconcile cannot restore from the stale pre-delete copied row.
        units = {unit.inventory_id: unit for unit in inventory.repository.list_units()}
        result, changes = compute_reconcile(original, units)
        assert changes == {} and result.pending_skipped
        assert compute_reconcile(recovered["sheet"].get_all_values(), units)[0].missing_from_sheet == []
        _, restored = act(recovered["inventory_lifecycle"], ids[0], "restore")
        assert restored["status"] == "Inventory" and restored["mirror_state"] == "synced"
        assert recovered["sheet"].get_all_values() == original
        assert inventory.repository.get(ids[0]).inventory_id == ids[0]
        events = ActivityBrowser(recovered["engine"]).browse(limit=50)["events"]
        assert sum(event["kind"] == "inventory.lifecycle" for event in events) == 2
        assert "inventory.lifecycle_journal" not in str(events)
        assert "source_message_id" not in str(events)
    finally:
        recovered["engine"].dispose()
        inventory.repository.engine.dispose()


def test_restore_refuses_reordered_headers_before_changing_database(monkeypatch, tmp_path):
    inventory = make_inventory(monkeypatch, tmp_path)
    workflow = isolated_workflows(inventory, sheet_path=tmp_path / "sales.json")
    try:
        body = purchase()
        ids, _ = inventory.confirm(body, inventory.review(body)["snapshot"])
        act(workflow["inventory_lifecycle"], ids[0], "delete")
        before = workflow["sheet"].get_all_values()
        reordered = [row[:] for row in before]
        reordered[0][0], reordered[0][1] = reordered[0][1], reordered[0][0]
        workflow["sheet"].replace_reviewed(before, reordered)
        deleted = inventory.repository.get(ids[0])
        with pytest.raises(ValueError, match="headers changed"):
            workflow["inventory_lifecycle"].review(owner="preview-owner", inventory_id=ids[0], operation="restore")
        assert inventory.repository.get(ids[0]) == deleted
        assert workflow["sheet"].get_all_values() == reordered
    finally:
        workflow["engine"].dispose()
        inventory.repository.engine.dispose()


@pytest.mark.parametrize("operation", ["delete", "restore"])
@pytest.mark.parametrize("after_save", [False, True])
def test_pending_lifecycle_restart_and_explicit_retry(monkeypatch, tmp_path, operation, after_save):
    inventory = make_inventory(monkeypatch, tmp_path)
    path = tmp_path / "sales.json"
    workflow = isolated_workflows(inventory, sheet_path=path)
    body = purchase()
    ids, _ = inventory.confirm(body, inventory.review(body)["snapshot"])
    if operation == "restore":
        act(workflow["inventory_lifecycle"], ids[0], "delete")
    replace = workflow["sheet"].replace_reviewed
    def uncertain(before, after):
        if after_save:
            replace(before, after)
        raise OSError("Synthetic failed/lost copied Sheet reply")
    with monkeypatch.context() as patch:
        patch.setattr(workflow["sheet"], "replace_reviewed", uncertain)
        request_id, result = act(workflow["inventory_lifecycle"], ids[0], operation)
    assert result["mirror_state"] == "pending"
    workflow["engine"].dispose()
    recovered = isolated_workflows(inventory, sheet_path=path)
    try:
        service = recovered["inventory_lifecycle"]
        assert service.get_by_request_id(owner="preview-owner", request_id=request_id)["mirror_state"] == "pending"
        _, synced = act(service, ids[0], "retry")
        assert synced["mirror_state"] == "synced"
        assert len(recovered["sheet"].get_all_values()) == (1 if operation == "delete" else 2)
        with pytest.raises(ValueError, match="pending"):
            service.review(owner="preview-owner", inventory_id=ids[0], operation="retry")
    finally:
        recovered["engine"].dispose()
        inventory.repository.engine.dispose()
