from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
import pytest
from sqlalchemy import update

from services.database_tables import inventory_units
from services.inventory_repository import InventoryRepository, InventoryUnitInput
from services.repricer_ghost import run_ghost
from services.repricer_log import RepricerLog, RunRecord
from services import repricer_run
from services.stockx_selling import StockxSellingReader
from tests.services.test_repricer_run import FakeReader, FakeIdSheet, payout
from tests.services.test_repricer_target import listing, market


def test_ghost_stopped_repeat_and_budget_are_saved(tmp_path, monkeypatch):
    path = tmp_path / 'ghost.sqlite3'
    repository, log = InventoryRepository(path), RepricerLog(path)
    unit, _ = repository.create_unit(InventoryUnitInput(
        location='TEST', purchase_date='11/14/2026', item_type='Footwear', style_code='TEST-100',
        product_name='Synthetic pair', size='10', price_paid=Decimal('50'), total_cost=Decimal('50'), status='Inventory'))
    with repository.engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == unit.inventory_id).values(stockx_listing_id='A'))
    before = deepcopy(repository.list_units())
    reader = FakeReader([listing('A', '150')], market(standard=('139', '140')), payouts={'A': payout('127.50')})
    sheet = FakeIdSheet(unit.inventory_id)
    sheet_before = deepcopy(sheet.rows)
    log.set_enabled(False, 'test')
    run_ghost('a' * 32, reader=reader, repository=repository, sheet=sheet, log=log)
    assert log.last_run().trigger == 'app_ghost'
    assert log.last_run().mode == 'shadow' and log.last_run().status == 'completed'
    assert log.last_run().requests_made == 3 and len(log.decisions('a' * 32)) == 1
    assert repository.list_units() == before
    run_ghost('a' * 32, reader=reader, repository=repository, sheet=sheet, log=log)
    assert reader.requests_made == 3
    monkeypatch.setattr(repricer_run, 'REPRICER_REQUEST_BUDGET', 2)
    run_ghost('b' * 32, reader=reader, repository=repository, sheet=sheet, log=log)
    assert log.last_run().status == 'failed' and log.last_run().requests_made == 2
    assert log.decisions('b' * 32) == []
    assert repository.list_units() == before
    assert sheet.rows == sheet_before
    repository.engine.dispose()
    log.engine.dispose()


def test_ghost_requires_explicit_dependencies_and_valid_id():
    with pytest.raises(ValueError):
        run_ghost('bad', reader=None, repository=None, sheet=None, log=None)
    with pytest.raises(ValueError):
        run_ghost('a' * 32, reader=None, repository=None, sheet=None, log=None)


def test_manual_preview_logs_stockx_status_without_provider_body(tmp_path, caplog):
    private_body = "private StockX response content"
    response = SimpleNamespace(status_code=401, text=private_body, stockx_attempts=2)
    reader = StockxSellingReader(max_requests=10, get=lambda *args, **kwargs: response, headers=lambda: {})
    path = tmp_path / "failed-preview.sqlite3"
    repository, log = InventoryRepository(path), RepricerLog(path)
    request_id = "f" * 32
    try:
        run_ghost(request_id, reader=reader, repository=repository, sheet=FakeIdSheet("INV-000001"), log=log,
                  trigger="app_active_review")
        run = log.last_run()
        assert run.status == "failed" and run.requests_made == 2
        assert log.decisions(request_id) == []
        assert f"trigger=app_active_review, run_id={request_id}" in caplog.text
        assert "building price decisions" in caplog.text and "stockx_status=401" in caplog.text
        assert private_body not in caplog.text and private_body not in run.note
    finally:
        repository.engine.dispose()
        log.engine.dispose()
