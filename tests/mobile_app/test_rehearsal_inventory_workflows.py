"""PostgreSQL workflow checks use temporary tables only in a local rehearsal DB."""
import os
from uuid import uuid4

import pytest
from sqlalchemy import MetaData, create_engine, make_url, update
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateTable

from mobile_app.direct_sale_preview import DirectSaleRequest
from mobile_app.direct_sales import FakeListingReader, IsolatedDirectSales
from mobile_app.inventory_edits import IsolatedInventoryEdits
from mobile_app.inventory_lifecycle import IsolatedInventoryLifecycle
from mobile_app.isolated_sheet_intake import FIELDS, IsolatedSheetIntake
from mobile_app.workflow_storage import validate_workflow_storage
from mobile_app.rehearsal_fakes import RehearsalWorkbook
from mobile_app.rehearsal_workflows import WorkbookSalesCopy
from services.database_tables import inventory_units, metadata
from services.inventory_repository import InventoryUnitInput
from services.phone_inventory import PhoneInventoryRepository
from services.sheets import SHEET_FIELD_HEADERS


def test_rehearsal_refuses_nonlocal_and_nonrehearsal_engines():
    for url in ('postgresql+psycopg://user:pass@production.example/store_rehearsal',
                'postgresql+psycopg://user:pass@127.0.0.1/production',
                'postgresql+psycopg://user:pass@127.0.0.1/store_rehearsal?host=other'):
        engine = create_engine(url)
        try:
            with pytest.raises(ValueError):
                validate_workflow_storage(engine, 'business_rehearsal', None)
        finally:
            engine.dispose()


@pytest.fixture
def pg_workflow(tmp_path):
    url = os.getenv('TEST_POSTGRES_DATABASE_URL', '').strip()
    if not url:
        pytest.skip('Set TEST_POSTGRES_DATABASE_URL to a local *_rehearsal database.')
    parsed = make_url(url)
    if parsed.host != '127.0.0.1' or not (parsed.database or '').endswith('_rehearsal'):
        pytest.skip('Workflow guard requires a local *_rehearsal database.')
    engine = create_engine(url, poolclass=StaticPool)
    validate_workflow_storage(engine, 'business_rehearsal', None)
    local_metadata = MetaData()
    for table in metadata.sorted_tables:
        table.to_metadata(local_metadata)._prefixes.append('TEMPORARY')
    with engine.begin() as connection:
        for table in local_metadata.sorted_tables:
            connection.execute(CreateTable(table))
    repo = PhoneInventoryRepository.for_engine(engine)
    unit, _ = repo.create_unit(InventoryUnitInput(location='Test', purchase_date='2026-11-01',
        item_type='Footwear', style_code='TEST-1', product_name='Test shoe', size='9',
        price_paid='100.00', total_cost='120.00'), app_request_id=uuid4().hex)
    repo.mark_sheet_synced(unit.inventory_id, 2)
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == unit.inventory_id)
                           .values(status='Inventory'))
    unit = repo.get(unit.inventory_id)
    headers = [SHEET_FIELD_HEADERS[field] for field in FIELDS]
    headers += ['Sale Date', 'Platform', 'Payout', 'Order Number', 'Profit', 'Margin', 'Floor Override']
    values = IsolatedSheetIntake._expected(vars(unit))
    workbook = RehearsalWorkbook.create(tmp_path / 'sheet.json',
        sales_rows=[headers, [values[field] for field in FIELDS] + [''] * 7],
        other_rows=[['Style']], hold_rows=[['Style']])
    sheet = WorkbookSalesCopy(workbook)
    yield engine, unit.inventory_id, sheet
    engine.dispose()


def test_postgres_edit_confirm_retry_and_undo(pg_workflow):
    engine, ident, _ = pg_workflow
    edits = IsolatedInventoryEdits(engine=engine, scope='business_rehearsal', test_database_path=None)
    changes = {'product_name': 'Changed test shoe'}
    review = edits.review(owner='tester', inventory_id=ident, changes=changes)
    request_id = uuid4().hex
    result = edits.confirm(owner='tester', inventory_id=ident, changes=changes,
                           request_id=request_id, review_token=review['review_token'])
    assert result['scope'] == 'business_rehearsal'
    assert edits.confirm(owner='tester', inventory_id=ident, changes=changes,
                         request_id=request_id, review_token='lost') == result
    undo = edits.review_undo(owner='tester', request_id=request_id)
    restored = edits.confirm_undo(owner='tester', request_id=request_id,
        undo_request_id=uuid4().hex, review_token=undo['review_token'])
    assert restored['after']['product_name'] == 'Test shoe'


def test_postgres_direct_sale_and_replay(pg_workflow):
    engine, ident, sheet = pg_workflow
    sales = IsolatedDirectSales(engine=engine, scope='business_rehearsal', test_database_path=None,
                                sheet=sheet, listing_reader=FakeListingReader())
    sale = DirectSaleRequest(ident, '2026-11-15T14:30:00-05:00', '200.00', net_received='173.00')
    review = sales.review(owner='tester', sale=sale)
    assert review['preview']['ready_for_confirmation']
    request_id = uuid4().hex
    saved = sales.confirm(owner='tester', sale=sale, request_id=request_id, review_token=review['review_token'])
    assert saved['scope'] == 'business_rehearsal' and saved['mirror_state'] == 'synced'
    assert sales.confirm(owner='tester', sale=sale, request_id=request_id, review_token='lost') == saved


def test_postgres_delete_restore(pg_workflow):
    engine, ident, sheet = pg_workflow
    lifecycle = IsolatedInventoryLifecycle(engine=engine, scope='business_rehearsal', test_database_path=None,
                                           sheet=sheet, listing_reader=FakeListingReader())
    for operation in ('delete', 'restore'):
        review = lifecycle.review(owner='tester', inventory_id=ident, operation=operation)
        result = lifecycle.confirm(owner='tester', inventory_id=ident, operation=operation,
                                   request_id=uuid4().hex, review_token=review['review_token'])
        assert result['scope'] == 'business_rehearsal' and result['mirror_state'] == 'synced'
