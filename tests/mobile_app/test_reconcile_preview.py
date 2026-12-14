from dataclasses import replace
from decimal import Decimal
import json
import sqlite3
import time

import pytest

from mobile_app.reconcile_preview import (
    CopiedSheetSnapshot, IsolatedInventorySnapshot, ReconcilePreview,
)
from mobile_app.server import create_app
from services.inventory_repository import InventoryRepository, InventoryUnitInput


HEADERS = ["Location", "Purchase Date", "Status", "Item Type", "Style Code", "Product Name",
           "Size", " Price Paid ", "Total Cost", "Inventory ID", "Floor Override"]


def row(identity="INV-000001", **changes):
    values = dict(zip(HEADERS, ["S1", "07/21/2026", "Inventory", "Footwear", "TEST-100", "TEST SHOE",
                              "10", "$100.00", "$113.00", identity, ""]))
    values.update(changes)
    return [values[key] for key in HEADERS]


@pytest.fixture
def repository(tmp_path):
    repo = InventoryRepository(tmp_path / "isolated.db")
    repo.import_unit("INV-000001", InventoryUnitInput(
        location="S1", purchase_date="07/21/2026", item_type="Footwear", style_code="TEST-100",
        product_name="TEST SHOE", size="10", status="Inventory", price_paid=Decimal("100.00"),
        total_cost=Decimal("113.00"),
    ), 2)
    return repo


def preview(repository, rows=None, units=None):
    return ReconcilePreview(scope="isolated_test", sheet=CopiedSheetSnapshot(rows if rows is not None else [HEADERS, row()]),
                            inventory=IsolatedInventorySnapshot(units if units is not None else repository.list_units()))


def dump(repository):
    with sqlite3.connect(repository.database_path) as connection:
        return tuple(connection.iterdump())


def test_preview_is_read_only_exact_and_matched_by_id(repository, monkeypatch):
    before = dump(repository)
    rows = [HEADERS, row("INV-000099"), row(**{"Total Cost": "$120.005"})]
    copied = preview(repository, rows)
    rows[2][8] = "$999.00"  # Materialized copy is independent of later fixture edits.
    monkeypatch.setattr(repository, "apply_field_changes", lambda *a, **k: pytest.fail("apply called"))
    monkeypatch.setattr(repository, "list_units", lambda: pytest.fail("request-time database read"))
    result = copied.snapshot()
    assert result["changes"] == [{"inventory_id": "INV-000001", "field": "total_cost", "old_value": "113.00", "new_value": "120.01"}]
    assert result["issue_counts"]["unknown_ids"] == 1
    assert result["needs_review"]
    assert result["read_only"] is True
    assert dump(repository) == before
    assert copied.snapshot()["changes"] == result["changes"]


def test_clean_diff_still_requires_review(repository):
    result = preview(repository, [HEADERS, row(**{"Total Cost": "$120.00"})]).snapshot()
    assert not any(result["issue_counts"].values())
    assert result["needs_review"] is True
    assert preview(repository).snapshot()["needs_review"] is False


@pytest.mark.parametrize("cost", ["", "-", "N/A", "$0", "NaN", "SECRET-TOKEN"])
def test_missing_or_invalid_money_blocks_without_default_zero(repository, cost):
    result = preview(repository, [HEADERS, row(**{"Total Cost": cost})]).snapshot()
    assert result["issue_counts"]["blocked"] == 1
    assert all(change["field"] != "total_cost" for change in result["changes"])
    assert any(change["field"] == "repricer_blocked" and change["new_value"] is True for change in result["changes"])
    assert "SECRET" not in json.dumps(result)


def test_missing_stored_money_remains_null(repository):
    unit = replace(repository.list_units()[0], total_cost=None)
    result = preview(repository, units=[unit]).snapshot()
    assert result["changes"][0]["old_value"] is None
    assert result["changes"][0]["new_value"] == "113.00"


def test_duplicates_and_wrong_identity_never_propose_shoe_or_cost_changes(repository):
    result = preview(repository, [HEADERS, row(), row(**{"Total Cost": "$120"})]).snapshot()
    assert result["issue_counts"]["duplicate_ids"] == 1
    assert result["changes"] == []
    result = preview(repository, [HEADERS, row(**{"Style Code": "SECRET-SHOE", "Size": "SECRET-SIZE"})]).snapshot()
    assert result["issue_counts"]["different_shoe"] == 1
    assert result["changes"] == [{"inventory_id": "INV-000001", "field": "identity_hold", "old_value": None, "new_value": "Present"}]
    assert "SECRET" not in json.dumps(result)


def test_pending_fields_and_held_units_are_reported(repository):
    unit = replace(repository.list_units()[0], sheet_pending_fields="status")
    result = preview(repository, [HEADERS, row(**{"Status": "Sold"})], [unit]).snapshot()
    assert result["issue_counts"]["pending_skipped"] == 1
    assert not result["changes"]
    unit = replace(unit, identity_hold="SECRET-TOKEN")
    result = preview(repository, [HEADERS, row(**{"Size": "11"})], [unit]).snapshot()
    assert result["issue_counts"]["identity_held"] == 1
    assert "SECRET" not in json.dumps(result)


def test_inventory_text_diff_preserves_values_but_bad_ids_are_not_serialized(repository):
    result = preview(repository, [HEADERS, row("SECRET-TOKEN"), row(**{"Product Name": "TEST SHOE RENAMED"})]).snapshot()
    assert result["issue_counts"]["malformed_ids"] == 1
    assert result["changes"][0]["old_value"] == "TEST SHOE"
    assert result["changes"][0]["new_value"] == "TEST SHOE RENAMED"
    assert "SECRET" not in json.dumps(result)
    assert "row" not in result["changes"][0]


def test_unbounded_text_is_unavailable_and_unrelated_fields_are_excluded(repository):
    unit = replace(repository.list_units()[0], source_identifier="SECRET-SOURCE", receipt_reference="SECRET-RECEIPT")
    result = preview(repository, [HEADERS, row(**{"Product Name": "X" * 201})], [unit]).snapshot()
    assert result["changes"][0]["new_value"] == "Unavailable"
    assert "SECRET" not in json.dumps(result)


def test_bounded_diff_reports_full_counts(repository):
    units = [replace(repository.list_units()[0], inventory_id=f"INV-{number:06d}") for number in range(1, 205)]
    result = preview(repository, [HEADERS] + [row(unit.inventory_id, **{"Total Cost": "$120"}) for unit in units], units).snapshot()
    assert len(result["changes"]) == 200
    assert result["change_count"] == result["changed_units"] == 204
    assert result["truncated"] is True


def test_rejects_live_adapters_scope_and_duplicate_inventory(repository):
    with pytest.raises(ValueError):
        ReconcilePreview(scope="business", sheet=None, inventory=None)
    with pytest.raises(ValueError):
        ReconcilePreview(scope="isolated_test", sheet=object(), inventory=repository)
    with pytest.raises(ValueError):
        IsolatedInventorySnapshot(repository.list_units() * 2)
    with pytest.raises(ValueError):
        create_app(inventory_mode="business_readonly", reconcile_preview=preview(repository))


def test_routes_only_expose_get_preview_and_safe_errors(repository):
    app = create_app(reconcile_preview=preview(repository))
    app.secret_key = "isolated-fixture-only"
    client = app.test_client()
    headers = {"X-Scan-Request": "1"}
    url = "/api/operations/reconcile-preview"
    assert client.get(url, base_url="https://localhost", headers=headers).status_code == 401
    with client.session_transaction() as session:
        session["authenticated_at"] = time.time()
    assert client.get(url, headers=headers).status_code == 403
    assert client.get("/reconcile").status_code == 200
    assert client.get("/assets/reconcile.mjs").status_code == 200
    assert client.get(url, base_url="https://localhost").status_code == 403
    assert client.get(url, base_url="https://localhost", headers={**headers, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get(url, base_url="https://localhost", headers={**headers, "Origin": "https://other.invalid"}).status_code == 403
    assert client.get(url + "?apply=true", base_url="https://localhost", headers=headers).status_code == 400
    assert client.post(url, json={"apply": True}, headers=headers).status_code == 405
    reply = client.get(url, base_url="https://localhost", headers=headers)
    assert reply.status_code == 200 and reply.json["read_only"] is True
    assert reply.headers["Cache-Control"] == "no-store"
    empty = create_app()
    empty.secret_key = "isolated-fixture-only"
    empty_client = empty.test_client()
    with empty_client.session_transaction() as session:
        session["authenticated_at"] = time.time()
    assert empty_client.get(url, base_url="https://localhost", headers=headers).status_code == 503
    broken = preview(repository, [["SECRET-HEADER"]])
    broken_app = create_app(reconcile_preview=broken)
    broken_app.secret_key = "isolated-fixture-only"
    broken_client = broken_app.test_client()
    with broken_client.session_transaction() as session:
        session["authenticated_at"] = time.time()
    error = broken_client.get(url, base_url="https://localhost", headers=headers)
    assert error.status_code == 503 and "SECRET" not in error.text
    with client.session_transaction() as session:
        session["authenticated_at"] = time.time() - 43201
    assert client.get(url, base_url="https://localhost", headers=headers).status_code == 401
