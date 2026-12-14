"""Production app workflows: guarded live Sheet adapter and business-scope flows."""
from decimal import Decimal
import json
import os
import re
from uuid import uuid4

import pytest
from sqlalchemy import MetaData, create_engine, make_url, select
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateTable

from mobile_app.live_sales_sheet import LiveSalesSheet, SheetChanged
from services.database_tables import inventory_units, metadata as tables

URL = os.getenv("TEST_REHEARSAL_DATABASE_URL", "").strip()
HEADERS = ["Inventory ID", "Location", "Purchase Date", "Status", "Item Type", "Style Code",
           "Product Name", "Size", "Price Paid", "Total Cost", "Receipt Reference",
           "Sale Date", "Platform", "Payout", "Order Number", "Profit", "Margin", "Notes"]


def unit_row(inventory_id, row_number, status="Inventory", notes=""):
    return [inventory_id, "Shop", "11/01/2026", status, "Footwear", "TEST-001", "Synthetic pair", "9",
            "100", "113", "", "", "", "", "", f"=N{row_number}-J{row_number}",
            f"=IFERROR(P{row_number}/N{row_number},\"\")", notes]


class FakeLiveWorksheet:
    """Typed cells like Google Sheets; Profit/Margin formulas compute from their own row."""

    def __init__(self, rows):
        self.cells = [row[:] for row in rows]
        self.deleted, self.inserted, self.writes = [], [], []

    def _display(self, index, row):
        if index == 0:
            return row[:]
        shown = []
        payout, cost = row[HEADERS.index("Payout")], row[HEADERS.index("Total Cost")]
        for column, cell in enumerate(row):
            if cell.startswith("=") and HEADERS[column] == "Profit":
                shown.append(f"{Decimal(payout) - Decimal(cost):.2f}" if payout else "-113.00")
            elif cell.startswith("=") and HEADERS[column] == "Margin":
                shown.append(f"{(Decimal(payout) - Decimal(cost)) / Decimal(payout):.2f}" if payout else "")
            else:
                shown.append(cell)
        return shown

    def get_all_values(self):
        width = len(self.cells[0])
        return [self._display(i, row + [""] * (width - len(row))) for i, row in enumerate(self.cells)]

    def col_values(self, column):
        return [row[column - 1] for row in self.get_all_values()]

    def row_values(self, number, value_render_option=None):
        return self.cells[number - 1][:] if value_render_option == "FORMULA" else self.get_all_values()[number - 1]

    def batch_update(self, data, value_input_option=None):
        assert value_input_option == "USER_ENTERED"
        for update in data:
            letters, number = re.fullmatch(r"([A-Z]+)([0-9]+)", update["range"]).groups()
            column = 0
            for letter in letters:
                column = column * 26 + ord(letter) - 64
            self.cells[int(number) - 1][column - 1] = str(update["values"][0][0])
            self.writes.append(update["range"])

    def delete_rows(self, index):
        self.deleted.append(index)
        del self.cells[index - 1]

    def insert_row(self, values, index, value_input_option=None, inherit_from_before=False):
        assert value_input_option == "USER_ENTERED" and inherit_from_before is True
        self.inserted.append(index)
        self.cells.insert(index - 1, list(values))


def live(rows):
    worksheet = FakeLiveWorksheet(rows)
    return LiveSalesSheet(lambda: worksheet), worksheet


def two_units():
    return [HEADERS[:], unit_row("INV-000001", 2), unit_row("INV-000002", 3, notes="box damaged")]


def test_views_hide_profit_and_margin_and_never_write_them():
    sheet, worksheet = live(two_units())
    rows = sheet.get_all_values()
    assert rows[1][HEADERS.index("Profit")] == "" and rows[0] == HEADERS
    with pytest.raises(ValueError):
        sheet.batch_update([{"range": "P2", "values": [["1"]]}], value_input_option="USER_ENTERED")
    with pytest.raises(ValueError):
        sheet.batch_update([{"range": "A1", "values": [["x"]]}], value_input_option="USER_ENTERED")
    sheet.batch_update([{"range": "D2", "values": [["Sold"]]}], value_input_option="USER_ENTERED")
    assert worksheet.cells[1][3] == "Sold" and worksheet.writes == ["D2"]


def test_delete_and_restore_one_row_with_its_formulas():
    sheet, worksheet = live(two_units())
    before = sheet.get_all_values()
    formulas = sheet.row_formulas(3)
    assert formulas[HEADERS.index("Profit")] == "=N3-J3"
    after = before[:2]
    sheet.replace_reviewed(before, after)
    assert worksheet.deleted == [3] and len(worksheet.cells) == 2
    sheet.replace_reviewed(before, after)  # already applied: no second delete
    assert worksheet.deleted == [3]
    with pytest.raises(ValueError):
        sheet.replace_reviewed(after, before)  # a restore needs the saved formulas
    sheet.replace_reviewed(after, before, inserted_formulas=formulas)
    assert worksheet.inserted == [3] and worksheet.cells[2] == formulas
    assert sheet.get_all_values() == before


def test_refuses_changed_tab_wrong_formulas_and_multi_row_changes():
    sheet, worksheet = live(two_units())
    before = sheet.get_all_values()
    worksheet.cells[2][1] = "Moved by hand"
    with pytest.raises(SheetChanged):
        sheet.replace_reviewed(before, before[:2])
    assert worksheet.deleted == []
    sheet, worksheet = live(two_units())
    before = sheet.get_all_values()
    with pytest.raises(ValueError):
        sheet.replace_reviewed(before, before[:1])  # two rows at once
    wrong = sheet.row_formulas(2)  # INV-000001's formulas
    sheet.replace_reviewed(before, before[:2])
    with pytest.raises(ValueError, match="another inventory ID"):
        sheet.replace_reviewed(before[:2], before, inserted_formulas=wrong)
    with pytest.raises(ValueError):
        sheet.append_copied_row(before[1])


def test_cell_edit_is_written_and_verified():
    sheet, worksheet = live(two_units())
    before = sheet.get_all_values()
    after = [row[:] for row in before]
    after[1][HEADERS.index("Location")] = "Warehouse"
    sheet.replace_reviewed(before, after)
    assert worksheet.writes == ["B2"]


def test_writes_hold_the_inventory_job_lock():
    import threading
    from services.inventory_jobs import InventoryBusy, exclusive
    from mobile_app import live_sales_sheet
    sheet, _ = live(two_units())
    held, release = threading.Event(), threading.Event()

    def job():
        with exclusive("daily sync"):
            held.set()
            release.wait(5)
    worker = threading.Thread(target=job)
    worker.start()
    held.wait(5)
    original = live_sales_sheet.LOCK_WAIT_SECONDS
    live_sales_sheet.LOCK_WAIT_SECONDS = 0.05
    try:
        with pytest.raises(InventoryBusy):
            with sheet._lock:
                pass
    finally:
        live_sales_sheet.LOCK_WAIT_SECONDS = original
        release.set()
        worker.join()
    with sheet._lock, sheet._lock:  # re-entrant for nested workflow steps
        pass


def test_business_scope_refuses_copied_sheets_and_sqlite():
    from mobile_app.direct_sales import CopiedSalesSheet
    from mobile_app.workflow_storage import validate_copied_workflow_sheet, validate_workflow_storage
    with pytest.raises(ValueError):
        validate_copied_workflow_sheet(CopiedSalesSheet([HEADERS[:]]), "business")
    engine = create_engine("sqlite://")
    try:
        with pytest.raises(ValueError):
            validate_workflow_storage(engine, "business", None)
    finally:
        engine.dispose()


def test_handoff_injects_app_workflows_only_when_approved(monkeypatch, tmp_path):
    from mobile_app import runner, standalone_handoff
    for approved in (True, False):
        path = tmp_path / "handoff.json"
        path.write_text(json.dumps({
            "old_owner_stopped": True, "jobs_to_start": ["inventory_daily"], "order_poll_policy_reviewed": False,
            "previous_order_poll_at": None, "live_repricing_approved": False, "purchase_intake_approved": False,
            "app_workflows_approved": approved, "reviewed_by": "owner", "reviewed_at": "2026-11-17"}),
            encoding="utf-8")
        monkeypatch.setenv("INVENTORYIQ_HANDOFF_FILE", str(path))
        monkeypatch.setattr("signal.signal", lambda *_: None)
        seen = {}
        monkeypatch.setattr(runner, "run", lambda stop, **kwargs: seen.update(kwargs))
        standalone_handoff.main()
        expected = standalone_handoff.business_workflows_factory if approved else None
        assert seen["business_workflows_factory"] is expected


def test_runner_refuses_workflows_without_approving_handoff(monkeypatch):
    from mobile_app import runner
    from mobile_app.production_business_runtime import ProductionJobHandoff
    for name, value in {"INVENTORYIQ_RUNTIME": "standalone", "PHONE_APP_ENABLED": "1",
                        "CREDENTIALS_BACKEND": "aws", "INVENTORYIQ_RUNTIME": "standalone"}.items():
        monkeypatch.setenv(name, value)
    handoff = ProductionJobHandoff(old_owner_stopped=True, jobs_to_start=frozenset({"inventory_daily"}))
    with pytest.raises(ValueError, match="App workflows"):
        runner.run(None, production_handoff=handoff, business_workflows_factory=lambda engine: {})


@pytest.fixture
def business():
    if not URL:
        pytest.skip("TEST_REHEARSAL_DATABASE_URL is not configured")
    url = make_url(URL)
    if url.get_backend_name() != "postgresql" or url.host != "127.0.0.1" or not (url.database or "").endswith("_rehearsal"):
        pytest.fail("Supply an explicit loopback rehearsal database.")
    engine = create_engine(url, poolclass=StaticPool)
    temporary = MetaData()
    with engine.begin() as connection:
        for table in tables.sorted_tables:
            copy = table.to_metadata(temporary)
            copy._prefixes.append("TEMPORARY")
            connection.execute(CreateTable(copy))
        for inventory_id, row_number in (("INV-000001", 2), ("INV-000002", 3)):
            connection.execute(inventory_units.insert().values(
                inventory_id=inventory_id, location="Shop", purchase_date="11/01/2026", item_type="Footwear",
                style_code="TEST-001", product_name="Synthetic pair", size="9", price_paid=100, total_cost=113,
                status="Inventory", sheet_sync_status="synced", sheet_row=row_number,
                created_at="2026-11-01", updated_at="2026-11-01"))
    from mobile_app.business_workflows import build_business_workflows
    from mobile_app.listing_evidence import StockxListingEvidence
    sheet, worksheet = live(two_units())
    reader = StockxListingEvidence(get=lambda *a, **k: pytest.fail("No listing is linked."), headers=lambda: {})
    try:
        yield build_business_workflows(engine, sheet=sheet, listing_reader=reader), worksheet, engine
    finally:
        engine.dispose()


def unit(engine, inventory_id):
    with engine.connect() as connection:
        return connection.execute(select(inventory_units).where(
            inventory_units.c.inventory_id == inventory_id)).mappings().one()


def test_edit_reaches_the_live_sheet_at_once_and_undo_restores_it(business):
    workflows, worksheet, engine = business
    edits = workflows["inventory_edits"]
    changes = {"location": "Warehouse"}
    review = edits.review(owner="owner", inventory_id="INV-000002", changes=changes)
    request_id = uuid4().hex
    saved = edits.confirm(owner="owner", inventory_id="INV-000002", changes=changes,
                          request_id=request_id, review_token=review["review_token"])
    assert saved["mirror_state"] == "synced"
    assert worksheet.cells[2][1] == "Warehouse" and worksheet.cells[2][-1] == "box damaged"
    assert unit(engine, "INV-000002")["sheet_pending_fields"] in (None, "")
    undo = edits.review_undo(owner="owner", request_id=request_id)
    undone = edits.confirm_undo(owner="owner", request_id=request_id, undo_request_id=uuid4().hex,
                                review_token=undo["review_token"])
    assert undone["mirror_state"] == "synced" and worksheet.cells[2][1] == "Shop"


def test_price_change_needs_the_total_cost_too(business):
    edits = business[0]["inventory_edits"]
    with pytest.raises(ValueError, match="Total cost"):
        edits.review(owner="owner", inventory_id="INV-000001", changes={"price_paid": "90.00"})
    review = edits.review(owner="owner", inventory_id="INV-000001",
                          changes={"price_paid": "90.00", "total_cost": "101.70"})
    assert review["review_token"]


def test_delete_removes_the_row_and_restore_puts_its_formulas_back(business):
    workflows, worksheet, engine = business
    lifecycle = workflows["inventory_lifecycle"]
    original = [row[:] for row in worksheet.cells]
    review = lifecycle.review(owner="owner", inventory_id="INV-000001", operation="delete")
    deleted = lifecycle.confirm(owner="owner", inventory_id="INV-000001", operation="delete",
                                request_id=uuid4().hex, review_token=review["review_token"])
    assert deleted["status"] == "Deleted" and deleted["mirror_state"] == "synced"
    assert worksheet.deleted == [2] and [row[0] for row in worksheet.cells] == ["Inventory ID", "INV-000002"]
    review = lifecycle.review(owner="owner", inventory_id="INV-000001", operation="restore")
    restored = lifecycle.confirm(owner="owner", inventory_id="INV-000001", operation="restore",
                                 request_id=uuid4().hex, review_token=review["review_token"])
    assert restored["status"] == "Inventory" and restored["mirror_state"] == "synced"
    assert worksheet.cells == original  # same row, same formulas, notes kept


def test_direct_sale_profit_formula_change_is_not_a_conflict(business):
    from mobile_app.direct_sale_preview import DirectSaleRequest
    workflows, worksheet, engine = business
    sales = workflows["direct_sales"]
    request = DirectSaleRequest("INV-000001", "2026-11-15T14:30:00-05:00", "200.00", net_received="180.00")
    review = sales.review(owner="owner", sale=request)
    result = sales.confirm(owner="owner", sale=request, request_id=uuid4().hex,
                           review_token=review["review_token"])
    assert result["mirror_state"] == "synced"
    row = worksheet.get_all_values()[1]
    assert row[HEADERS.index("Status")] == "Sold" and row[HEADERS.index("Payout")] == "180.00"
    assert row[HEADERS.index("Profit")] == "67.00"  # the Sheet's own formula, untouched
    assert worksheet.cells[1][HEADERS.index("Profit")] == "=N2-J2"
