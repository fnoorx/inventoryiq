from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from mobile_app.sync_resolution import SyncResolution, _equal
from services.sheets import resolve_sheet_columns
from services.database_tables import inventory_units
from tests.mobile_app.test_rehearsal_inventory_workflows import pg_workflow


def test_comparison_preserves_missing_values_and_accepts_display_formats():
    assert _equal('price_paid', '$1,234.50', Decimal('1234.50'))
    assert not _equal('price_paid', '', Decimal('0'))
    assert _equal('floor_override', '-', None)
    assert _equal('purchase_date', '2026-01-02', '01/02/2026')
    assert not _equal('purchase_date', 'unreadable', None)


def test_mixed_directions_and_unsupported_sheet_values_are_rejected():
    controller = object.__new__(SyncResolution)
    entries = [dict(field='price_paid', different=True, sheet_allowed=True, sheet_value='100.00'),
               dict(field='stockx_listing_id', different=True, sheet_allowed=False, sheet_value='xyz')]
    controller._inspect = lambda snapshot, inventory_id: (1, {'price_paid': 1}, entries, {})
    snapshot = {'tab': [['Price Paid'], ['90']], 'unit': {'unit': {}, 'linked': {}, 'sales': []}}
    with pytest.raises(ValueError, match='one source'):
        controller._plan(snapshot, 'INV-000001', {'price_paid': 'app', 'stockx_listing_id': 'sheet'})
    with pytest.raises(ValueError, match='not supported'):
        controller._plan(snapshot, 'INV-000001', {'stockx_listing_id': 'sheet'})


def test_sheet_money_cannot_be_rounded_silently():
    controller = object.__new__(SyncResolution)
    entry = dict(field='price_paid', different=True, sheet_allowed=True, sheet_value='100.005')
    change = type('Change', (), {'new_value': Decimal('100.01')})()
    controller._inspect = lambda snapshot, inventory_id: (1, {}, [entry], {'price_paid': change})
    snapshot = {'tab': [[], []], 'unit': {'unit': {}, 'linked': {}, 'sales': []}}
    with pytest.raises(ValueError, match='more than two decimal'):
        controller._plan(snapshot, 'INV-000001', {'price_paid': 'sheet'})


def test_postgres_review_confirm_both_directions_and_stale_snapshot(pg_workflow):
    engine, inventory_id, sheet = pg_workflow
    controller = SyncResolution(engine=engine, scope='business_rehearsal', test_database_path=None, sheet=sheet)
    before = sheet.get_all_values()
    cols = resolve_sheet_columns(before[0], required=('product_name',))
    edited = [row[:] for row in before]
    edited[1][cols['product_name'] - 1] = 'Copied name'
    sheet.replace_reviewed(before, edited)
    comparison = controller.inspect(owner='tester', inventory_id=inventory_id)
    assert next(x for x in comparison['fields'] if x['field'] == 'product_name')['different']
    review = controller.review(owner='tester', inventory_id=inventory_id, choices={'product_name': 'sheet'})
    request_id = uuid4().hex
    result = controller.confirm(owner='tester', request_id=request_id, review_token=review['review_token'])
    assert result['status'] == 'completed'
    assert controller.confirm(owner='tester', request_id=request_id, review_token=review['review_token']) == result
    edited2 = [row[:] for row in edited]
    edited2[1][cols['product_name'] - 1] = 'Another name'
    sheet.replace_reviewed(edited, edited2)
    stale = controller.review(owner='tester', inventory_id=inventory_id, choices={'product_name': 'app'})
    edited3 = [row[:] for row in edited2]
    edited3[1][cols['product_name'] - 1] = 'Third name'
    sheet.replace_reviewed(edited2, edited3)
    with pytest.raises(ValueError, match='changed'):
        controller.confirm(owner='tester', request_id=uuid4().hex, review_token=stale['review_token'])
    review = controller.review(owner='tester', inventory_id=inventory_id, choices={'product_name': 'app'})
    result = controller.confirm(owner='tester', request_id=uuid4().hex, review_token=review['review_token'])
    assert result['status'] == 'completed'
    assert sheet.get_all_values()[1][cols['product_name'] - 1] == 'Copied name'


def test_postgres_linked_costs_require_acknowledgement_and_preserve_listing(pg_workflow):
    engine, inventory_id, sheet = pg_workflow
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == inventory_id)
                           .values(stockx_listing_id='listing-1'))
    before = sheet.get_all_values()
    columns = resolve_sheet_columns(before[0], required=('price_paid', 'total_cost'))
    edited = [row[:] for row in before]
    edited[1][columns['price_paid'] - 1] = '105.00'
    edited[1][columns['total_cost'] - 1] = '130.00'
    sheet.replace_reviewed(before, edited)
    controller = SyncResolution(engine=engine, scope='business_rehearsal', test_database_path=None, sheet=sheet)
    with pytest.raises(ValueError, match='both differing'):
        controller.review(owner='tester', inventory_id=inventory_id, choices={'price_paid': 'sheet'})
    review = controller.review(owner='tester', inventory_id=inventory_id,
                               choices={'price_paid': 'sheet', 'total_cost': 'sheet'})
    assert review['requires_listing_acknowledgement']
    request_id = uuid4().hex
    with pytest.raises(ValueError, match='Acknowledge'):
        controller.confirm(owner='tester', request_id=request_id, review_token=review['review_token'])
    result = controller.confirm(owner='tester', request_id=request_id, review_token=review['review_token'],
                                acknowledge_listing_risk=True)
    assert result['status'] == 'completed'
    with engine.connect() as connection:
        unit = connection.execute(select(inventory_units).where(inventory_units.c.inventory_id == inventory_id)).mappings().one()
    assert Decimal(str(unit['price_paid'])) == Decimal('105.00')
    assert Decimal(str(unit['total_cost'])) == Decimal('130.00')
    assert unit['stockx_listing_id'] == 'listing-1'
    assert not unit['repricer_blocked'] and unit['repricer_block_reason'] is None
    assert sheet.get_all_values() == edited


def test_postgres_pending_fields_are_cleared_only_after_selected_values_match(pg_workflow):
    engine, inventory_id, sheet = pg_workflow
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == inventory_id)
                           .values(sheet_pending_fields='price_paid,product_name', sheet_sync_status='pending',
                                   sheet_sync_error='retry needed'))
    before = sheet.get_all_values()
    columns = resolve_sheet_columns(before[0], required=('product_name', 'price_paid'))
    edited = [row[:] for row in before]
    edited[1][columns['product_name'] - 1] = 'Older name'
    edited[1][columns['price_paid'] - 1] = '95.00'
    sheet.replace_reviewed(before, edited)
    controller = SyncResolution(engine=engine, scope='business_rehearsal', test_database_path=None, sheet=sheet)
    inspected = controller.inspect(owner='tester', inventory_id=inventory_id)
    assert inspected['product']['inventory_id'] == inventory_id
    assert next(x for x in inspected['fields'] if x['field'] == 'product_name')['pending']
    review = controller.review(owner='tester', inventory_id=inventory_id, choices={'product_name': 'app'})
    controller.confirm(owner='tester', request_id=uuid4().hex, review_token=review['review_token'])
    with engine.connect() as connection:
        unit = connection.execute(select(inventory_units).where(inventory_units.c.inventory_id == inventory_id)).mappings().one()
    assert unit['sheet_pending_fields'] == 'price_paid' and unit['sheet_sync_status'] == 'pending'
    review = controller.review(owner='tester', inventory_id=inventory_id, choices={'price_paid': 'sheet'})
    controller.confirm(owner='tester', request_id=uuid4().hex, review_token=review['review_token'])
    with engine.connect() as connection:
        unit = connection.execute(select(inventory_units).where(inventory_units.c.inventory_id == inventory_id)).mappings().one()
    assert unit['sheet_pending_fields'] is None and unit['sheet_sync_status'] == 'synced'
    assert unit['sheet_sync_error'] is None and Decimal(str(unit['price_paid'])) == Decimal('95.00')
