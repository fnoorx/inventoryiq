from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import update
from itsdangerous import URLSafeTimedSerializer

from mobile_app.preview_repricer import FakePreviewSelling, FakePreviewSheet, SYNTHETIC
from services.database_tables import inventory_units
from services.inventory_repository import InventoryRepository, InventoryUnitInput
from services.repricer_app import RepricerControls
from services.repricer_exception import RepricerException
from services.repricer_log import RepricerLog


@pytest.fixture
def exception_service(tmp_path):
    # Exercise the decision path on an isolated SQLite database; production
    # construction still requires the guarded local PostgreSQL rehearsal.
    path = tmp_path / 'exceptions.sqlite'
    repo, log = InventoryRepository(path), RepricerLog(path)
    row = SYNTHETIC[0]
    unit, _ = repo.create_unit(InventoryUnitInput(location='Test', purchase_date='2026-11-01', item_type='Footwear',
        style_code=row[2], product_name=row[3], size=row[4], price_paid=Decimal(row[5]), total_cost=Decimal(row[5]), status='Inventory'))
    with repo.engine.begin() as conn:
        conn.execute(update(inventory_units).where(inventory_units.c.inventory_id == unit.inventory_id).values(stockx_listing_id=row[1]))
    reader = FakePreviewSelling(rows=[row]); sheet = FakePreviewSheet([unit.inventory_id])
    service = RepricerException.__new__(RepricerException)
    service.repository, service.log = repo, log
    service.reader_factory, service.sheet_factory = lambda _: reader, lambda: sheet
    service.reader_type, service.sheet_type = FakePreviewSelling, FakePreviewSheet
    service.controls = RepricerControls(log)
    service.signer = URLSafeTimedSerializer('test-only-key', salt='rehearsal-price-exception')
    yield service, unit, reader, sheet
    repo.engine.dispose(); log.engine.dispose()


def test_review_confirm_and_retry_are_one_patch(exception_service):
    service, unit, reader, _ = exception_service
    review = service.review(owner='owner', inventory_id=unit.inventory_id, proposed_ask='50')
    assert review['warnings'] and review['estimated_profit'].startswith('-')
    request_id = uuid4().hex
    result = service.confirm(owner='owner', request_id=request_id, review_token=review['review_token'], acknowledge_exception=True)
    assert result['status'] == 'confirmed' and len(reader.patches) == 1
    repeat = service.confirm(owner='owner', request_id=request_id, review_token=review['review_token'], acknowledge_exception=True)
    assert repeat['repeated'] and len(reader.patches) == 1
    assert service.status(owner='owner', request_id=request_id)['status'] == 'confirmed'
    assert service.status(owner='other', request_id=request_id) is None
    from mobile_app.activity import ActivityBrowser
    kinds = [event['kind'] for event in ActivityBrowser(service.log.engine).browse()['events']]
    assert kinds.count('repricer.exception') == 2
    assert 'repricer.exception_journal' not in kinds


def test_stale_sheet_and_owner_block_before_patch(exception_service):
    service, unit, reader, sheet = exception_service
    review = service.review(owner='owner', inventory_id=unit.inventory_id, proposed_ask='50')
    with pytest.raises(ValueError):
        service.confirm(owner='other', request_id=uuid4().hex, review_token=review['review_token'], acknowledge_exception=True)
    sheet.rows[0].append('change')
    with pytest.raises(ValueError, match='changed'):
        service.confirm(owner='owner', request_id=uuid4().hex, review_token=review['review_token'], acknowledge_exception=True)
    assert reader.patches == []


def test_rehearsal_constructor_rejects_sqlite(tmp_path):
    repo, log = InventoryRepository(tmp_path / 'guard.sqlite'), RepricerLog(tmp_path / 'guard.sqlite')
    with pytest.raises(ValueError, match='local rehearsal'):
        RepricerException(scope='business_rehearsal', repository=repo, log=log, reader_factory=lambda _: None, sheet_factory=lambda: None)
    repo.engine.dispose(); log.engine.dispose()


def test_uncertain_patch_is_never_retried_and_blocks_later_writes(exception_service):
    service, unit, reader, _ = exception_service
    review = service.review(owner='owner', inventory_id=unit.inventory_id, proposed_ask='50')
    request_id = uuid4().hex
    def uncertain(listing_id, amount):
        reader.patches.append((listing_id, amount))
        raise TimeoutError('lost reply')
    reader.update_listing_once = uncertain
    first = service.confirm(owner='owner', request_id=request_id, review_token=review['review_token'], acknowledge_exception=True)
    assert first['status'] == 'uncertain'
    assert service.controls.active_block_reason() is not None
    assert service.confirm(owner='owner', request_id=request_id, review_token=review['review_token'], acknowledge_exception=True)['repeated']
    assert len(reader.patches) == 1


def test_acknowledgement_and_pause_cannot_be_overridden(exception_service):
    service, unit, reader, _ = exception_service
    review = service.review(owner='owner', inventory_id=unit.inventory_id, proposed_ask='50')
    with pytest.raises(ValueError, match='Confirm'):
        service.confirm(owner='owner', request_id=uuid4().hex, review_token=review['review_token'], acknowledge_exception=False)
    service.log.set_enabled(False, 'owner')
    with pytest.raises(ValueError, match='paused'):
        service.confirm(owner='owner', request_id=uuid4().hex, review_token=review['review_token'], acknowledge_exception=True)
    assert reader.patches == []


def test_postgres_rehearsal_fake_flow_on_temporary_tables(tmp_path):
    import os
    from sqlalchemy import MetaData, create_engine, make_url
    from sqlalchemy.pool import StaticPool
    from sqlalchemy.schema import CreateTable
    from mobile_app.rehearsal_fakes import RehearsalWorkbook
    from services.database_tables import (activity_events, inventory_id_sequence, inventory_units,
        repricer_app_controls, repricer_decisions, repricer_runs, repricer_state)

    url = os.getenv('TEST_REHEARSAL_DATABASE_URL', '').strip()
    if not url:
        pytest.skip('Set TEST_REHEARSAL_DATABASE_URL to a local *_rehearsal PostgreSQL database.')
    parsed = make_url(url)
    if (parsed.get_backend_name() != 'postgresql' or parsed.host != '127.0.0.1' or parsed.query
            or not (parsed.database or '').endswith('_rehearsal')):
        pytest.fail('Only a local PostgreSQL *_rehearsal database is allowed.')
    engine = create_engine(url, poolclass=StaticPool)
    metadata = MetaData()
    tables = (inventory_id_sequence, inventory_units, repricer_state, repricer_runs,
              repricer_decisions, repricer_app_controls, activity_events)
    with engine.begin() as connection:
        for table in tables:
            temporary = table.to_metadata(metadata)
            temporary._prefixes.append('TEMPORARY')
            connection.execute(CreateTable(temporary))
    repo = InventoryRepository.__new__(InventoryRepository); repo.engine = engine
    log = RepricerLog.__new__(RepricerLog); log.engine = engine
    row = SYNTHETIC[0]
    try:
        unit, _ = repo.create_unit(InventoryUnitInput(location='Test', purchase_date='2026-11-01', item_type='Footwear',
            style_code=row[2], product_name=row[3], size=row[4], price_paid=Decimal(row[5]), total_cost=Decimal(row[5]), status='Inventory'))
        with engine.begin() as connection:
            connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == unit.inventory_id).values(stockx_listing_id=row[1]))
        book = RehearsalWorkbook.create(tmp_path / 'sheet.json', sales_rows=[['Inventory ID'], [unit.inventory_id]],
                                       other_rows=[['Style']], hold_rows=[['Style']])
        reader = FakePreviewSelling(rows=[row])
        service = RepricerException(scope='business_rehearsal', repository=repo, log=log,
                                    reader_factory=lambda _: reader, sheet_factory=lambda: book.sales)
        review = service.review(owner='owner', inventory_id=unit.inventory_id, proposed_ask='50')
        request_id = uuid4().hex
        result = service.confirm(owner='owner', request_id=request_id, review_token=review['review_token'], acknowledge_exception=True)
        assert result['status'] == 'confirmed' and len(reader.patches) == 1
        assert service.status(owner='owner', request_id=request_id)['status'] == 'confirmed'
        assert service.status(owner='other', request_id=request_id) is None
    finally:
        engine.dispose()


def test_missing_payout_and_spent_budget_never_patch(exception_service):
    from services.repricer_run import DAILY_REQUEST_CAP
    service, unit, reader, _ = exception_service
    reader.listing_payout = lambda _: None
    with pytest.raises(ValueError, match='payout'):
        service.review(owner='owner', inventory_id=unit.inventory_id, proposed_ask='50')
    assert reader.patches == []
    # Failed reads still consume the shared daily request ledger.
    assert service.log.requests_on(__import__('datetime').datetime.now(__import__('datetime').timezone.utc).date().isoformat()) > 0
    service.log.requests_on = lambda _: DAILY_REQUEST_CAP
    with pytest.raises(ValueError, match='budget'):
        service.review(owner='owner', inventory_id=unit.inventory_id, proposed_ask='50')
    assert reader.patches == []


def test_orphan_claim_is_owner_bound_and_cannot_resend(exception_service):
    import json
    from services.activity_events import record_activity
    service, unit, reader, _ = exception_service
    review = service.review(owner='owner', inventory_id=unit.inventory_id, proposed_ask='50')
    request_id = uuid4().hex
    token = service.signer.loads(review['review_token'])
    from services.repricer_exception import _digest
    with service.log.engine.begin() as connection:
        record_activity(connection, event_key=f'repricer-exception:{request_id}:claim',
            kind='repricer.exception_journal', status='started', severity='info', title='Claim', summary='Claim',
            detail=json.dumps({'owner': service._owner('owner'), 'token': _digest({'owner': 'owner', 'review': token}),
                               'inventory_id': unit.inventory_id}))
    assert service.status(owner='owner', request_id=request_id)['status'] == 'needs_review'
    assert service.status(owner='other', request_id=request_id) is None
    assert service.confirm(owner='owner', request_id=request_id, review_token=review['review_token'], acknowledge_exception=True)['repeated']
    assert reader.patches == []


def test_daily_limit_only_exception_and_changed_market(exception_service):
    service, unit, reader, _ = exception_service
    review = service.review(owner='owner', inventory_id=unit.inventory_id, proposed_ask='125')
    assert review['warnings'] == ['Exceeds the daily price-drop limit.']
    reader._rows[unit.stockx_listing_id if unit.stockx_listing_id else SYNTHETIC[0][1]]['rival'] = Decimal('130')
    with pytest.raises(ValueError, match='changed'):
        service.confirm(owner='owner', request_id=uuid4().hex, review_token=review['review_token'], acknowledge_exception=True)
    assert reader.patches == []


def test_request_status_route_is_owner_bound_and_requires_session(exception_service):
    import time
    from flask import Flask
    from mobile_app.repricer_exception_routes import register_repricer_exception
    service, unit, _, _ = exception_service
    # Route's exact-type check is retained; the service fixture supplies only fakes.
    app = Flask(__name__); app.secret_key = 'test-only'
    app.extensions['business_auth_origin'] = 'https://inventory.example'
    register_repricer_exception(app, controller=service)
    client = app.test_client(); headers = {'Origin': 'https://inventory.example', 'X-Scan-Request': '1'}
    review = service.review(owner='owner', inventory_id=unit.inventory_id, proposed_ask='50')
    request_id = uuid4().hex
    service.confirm(owner='owner', request_id=request_id, review_token=review['review_token'], acknowledge_exception=True)
    path = '/api/repricer-exception/requests/' + request_id
    assert client.get(path, base_url='https://inventory.example', headers=headers).status_code == 401
    with client.session_transaction(base_url='https://inventory.example') as session:
        session['business_user'] = 'other'; session['business_until'] = time.time() + 60
    assert client.get(path, base_url='https://inventory.example', headers=headers).status_code == 404
    with client.session_transaction(base_url='https://inventory.example') as session:
        session['business_user'] = 'owner'
    result = client.get(path, base_url='https://inventory.example', headers=headers)
    assert result.status_code == 200 and result.get_json()['status'] == 'confirmed'


def test_postgres_guard_blocks_inventory_and_pause_edits_during_patch(tmp_path):
    import os
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from sqlalchemy import create_engine, insert, make_url
    from mobile_app.rehearsal_fakes import RehearsalWorkbook
    from services.database_tables import (activity_events, inventory_id_sequence, inventory_units, metadata,
        repricer_app_controls, repricer_decisions, repricer_runs, repricer_state)

    url = os.getenv('TEST_REHEARSAL_DATABASE_URL', '').strip()
    if not url:
        pytest.skip('Set TEST_REHEARSAL_DATABASE_URL to a local *_rehearsal PostgreSQL database.')
    parsed = make_url(url)
    if (parsed.get_backend_name() != 'postgresql' or parsed.host != '127.0.0.1' or parsed.query
            or not (parsed.database or '').endswith('_rehearsal')):
        pytest.fail('Only a local PostgreSQL *_rehearsal database is allowed.')
    schema = 'codex_exception_lock_' + uuid4().hex
    base = create_engine(url)
    with base.begin() as connection:
        # The identifier is a fixed prefix followed by generated hex only.
        connection.exec_driver_sql(f'CREATE SCHEMA {schema}')
    base.dispose()
    engine = create_engine(url, connect_args={'options': f'-csearch_path={schema}'})
    metadata.create_all(engine, tables=[inventory_id_sequence, inventory_units, repricer_state, repricer_runs,
                                        repricer_decisions, repricer_app_controls, activity_events])
    repo = InventoryRepository.__new__(InventoryRepository); repo.engine = engine
    log = RepricerLog.for_engine(engine)
    row = SYNTHETIC[0]
    unit, _ = repo.create_unit(InventoryUnitInput(location='Test', purchase_date='2026-11-01', item_type='Footwear',
        style_code=row[2], product_name=row[3], size=row[4], price_paid=Decimal(row[5]), total_cost=Decimal(row[5]), status='Inventory'))
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == unit.inventory_id).values(stockx_listing_id=row[1]))
        connection.execute(insert(repricer_app_controls).values(name='pause', value='running', version=1,
            request_id=uuid4().hex, changed_by='owner', changed_at='2026-01-01T00:00:00+00:00'))
    book = RehearsalWorkbook.create(tmp_path / 'lock-sheet.json', sales_rows=[['Inventory ID'], [unit.inventory_id]],
                                    other_rows=[['Style']], hold_rows=[['Style']])
    reader = FakePreviewSelling(rows=[row])
    entered, release = threading.Event(), threading.Event()
    original = reader.update_listing_once
    def gated_patch(listing_id, amount):
        entered.set()
        if not release.wait(8): raise TimeoutError('Test did not release fake patch.')
        return original(listing_id, amount)
    reader.update_listing_once = gated_patch
    service = RepricerException(scope='business_rehearsal', repository=repo, log=log,
                                reader_factory=lambda _: reader, sheet_factory=lambda: book.sales)
    review = service.review(owner='owner', inventory_id=unit.inventory_id, proposed_ask='50')
    attempted_inventory, finished_inventory = threading.Event(), threading.Event()
    attempted_pause, finished_pause = threading.Event(), threading.Event()
    def change_inventory():
        with engine.begin() as connection:
            attempted_inventory.set()
            connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == unit.inventory_id).values(total_cost=Decimal('75')))
        finished_inventory.set()
    def change_pause():
        with engine.begin() as connection:
            attempted_pause.set()
            connection.execute(update(repricer_app_controls).where(repricer_app_controls.c.name == 'pause').values(value='paused'))
        finished_pause.set()
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            confirmation = pool.submit(service.confirm, owner='owner', request_id=uuid4().hex,
                                       review_token=review['review_token'], acknowledge_exception=True)
            try:
                assert entered.wait(5), 'Confirmation did not reach the fake PATCH.'
                inventory_change, pause_change = pool.submit(change_inventory), pool.submit(change_pause)
                assert attempted_inventory.wait(3) and attempted_pause.wait(3)
                assert not finished_inventory.wait(0.3)
                assert not finished_pause.wait(0.3)
            finally:
                release.set()
            assert confirmation.result(timeout=8)['status'] == 'confirmed'
            inventory_change.result(timeout=8); pause_change.result(timeout=8)
            assert finished_inventory.is_set() and finished_pause.is_set()
    finally:
        release.set()
        engine.dispose()
    # The isolated schema is intentionally retained: deleting data requires the owner's explicit request.
