"""Reviewed status, sale and cost corrections on synthetic isolated data only."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.exc import IntegrityError

from mobile_app.copied_sheet_retry import CopiedSheetRetry
from mobile_app.direct_sale_preview import DirectSaleRequest
from mobile_app.direct_sales import FakeListingReader, IsolatedDirectSales
from mobile_app.inventory_edits import ASK_BELOW_FLOOR, ASK_UNVERIFIED, IsolatedInventoryEdits
from mobile_app.inventory_lifecycle import IsolatedInventoryLifecycle
from mobile_app.listing_evidence import StockxListingEvidence
from services.database_tables import (activity_events, app_sale_items, app_sales, app_shipments, inventory_audit,
    inventory_units, packing_cartons, packing_items, processed_stockx_orders, repricer_decisions,
    repricer_runs)
from services.inventory_reconcile import compute_reconcile
from services.inventory_repository import FieldChange, InventoryRepository
from services.processed_order_repository import ProcessedOrderRepository
from tests.mobile_app.test_isolated_receiving import flow  # noqa: F401  (fixture)
from tests.services.test_stockx_order_sheet_sync import add_unit, run as run_order_sync, sale, sheet_from


def editor(flow):
    _, engine, path, _, _, _ = flow
    return IsolatedInventoryEdits(engine=engine, scope='isolated_test', test_database_path=path)


def apply(edit, ident, changes, *, ack=False, request_id=None):
    review = edit.review(owner='tester', inventory_id=ident, changes=changes)
    request_id = request_id or uuid4().hex
    result = edit.confirm(owner='tester', inventory_id=ident, changes=changes, request_id=request_id,
                          review_token=review['review_token'], acknowledge_unsafe_ask=ack)
    return request_id, review, result


def unit(engine, ident):
    with engine.connect() as connection:
        return connection.execute(select(inventory_units).where(inventory_units.c.inventory_id == ident)).mappings().one()


def mark_synced(engine, ident):
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(
            sheet_sync_status='synced', sheet_pending_fields=None))


def undo(edit, request_id):
    review = edit.review_undo(owner='tester', request_id=request_id)
    return edit.confirm_undo(owner='tester', request_id=request_id, undo_request_id=uuid4().hex,
                             review_token=review['review_token'])


def sell_direct(flow, net='1.50'):
    _, engine, path, ident, sheet, receiver = flow
    review = receiver.review(owner='tester', inventory_id=ident)
    receiver.confirm(owner='tester', inventory_id=ident, request_id=uuid4().hex,
                     review_token=review['review_token'], physical_possession=True)
    sales = IsolatedDirectSales(engine=engine, scope='isolated_test', test_database_path=path,
                                sheet=sheet, listing_reader=FakeListingReader())
    request = DirectSaleRequest(ident, '2026-11-15T14:30:00-05:00', '2.00', net_received=net)
    reviewed = sales.review(owner='tester', sale=request)
    result = sales.confirm(owner='tester', sale=request, request_id=uuid4().hex,
                           review_token=reviewed['review_token'])
    assert result['mirror_state'] == 'synced'
    with engine.connect() as connection:
        return connection.execute(select(app_sales)).mappings().one()


def pack(engine, ident, *, sale_id=None, ship=False):
    with engine.begin() as connection:
        connection.execute(packing_cartons.insert().values(carton_id='carton', create_request_id=uuid4().hex,
            owner='tester', label='Box', state='sealed' if ship else 'open', created_at='2026-11-16'))
        connection.execute(packing_items.insert().values(assignment_id='assignment', carton_id='carton',
            inventory_id=ident, pack_request_id=uuid4().hex, owner='tester', state='packed', packed_at='2026-11-16'))
        if ship:
            connection.execute(app_shipments.insert().values(shipment_id='shipment', request_id=uuid4().hex,
                owner='tester', sale_id=sale_id, carton_id='carton', inventory_id=ident, state='ready',
                review_fingerprint='test', created_at='2026-11-16'))


def decision(engine, listing, ask, *, kind='STANDARD', live_status=None, proposed=None, started='2026-11-16T09:00:00Z'):
    run_id = uuid4().hex
    with engine.begin() as connection:
        connection.execute(repricer_runs.insert().values(run_id=run_id, trigger='test', utc_day='2026-11-16',
                                                         started_at=started, status='completed'))
        connection.execute(repricer_decisions.insert().values(decision_id=uuid4().hex, run_id=run_id,
            listing_id=listing, inventory_type=kind, current_ask=ask, proposed=proposed,
            live_status=live_status, action='hold'))


# 1. Status changes -----------------------------------------------------------------

def test_free_status_moves_need_no_extra_details_and_undo(flow):
    _, engine, _, ident, _, _ = flow
    edit = editor(flow)
    for status in ('Inventory', 'On Hold', 'Personal', 'Consigned', 'Pending'):
        request_id, review, result = apply(edit, ident, {'status': status})
        assert review['profit'] == {'before': None, 'after': None}
        assert result['after']['status'] == status and result['mirror_state'] == 'pending'
        assert unit(engine, ident)['sheet_pending_fields'] == 'status'
        mark_synced(engine, ident)
    undone = undo(edit, request_id)
    assert undone['after']['status'] == 'Consigned'
    with pytest.raises(ValueError, match='Delete'):
        edit.review(owner='tester', inventory_id=ident, changes={'status': 'Deleted'})
    with pytest.raises(ValueError, match='status'):
        edit.review(owner='tester', inventory_id=ident, changes={'status': 'Lost'})


def test_unsold_to_sold_requires_sale_details_and_shows_decimal_profit(flow):
    _, engine, _, ident, _, _ = flow
    edit = editor(flow)
    with pytest.raises(ValueError, match='sale date, payout and platform'):
        edit.review(owner='tester', inventory_id=ident, changes={'status': 'Sold', 'platform': 'Private'})
    for bad in ('0', '0.00', '-1', '1.234', ''):
        with pytest.raises(ValueError, match='positive amount'):
            edit.review(owner='tester', inventory_id=ident, changes={
                'status': 'Sold', 'sale_date': '2026-11-15', 'payout': bad, 'platform': 'Private'})
    with pytest.raises(ValueError, match='only to Sold'):
        edit.review(owner='tester', inventory_id=ident, changes={'payout': '10.00'})
    changes = {'status': 'Sold', 'sale_date': '2026-11-15', 'payout': '150.00', 'platform': 'Private', 'order_number': ''}
    request_id, review, result = apply(edit, ident, changes)
    assert review['profit'] == {'before': None, 'after': '149.87'}
    assert result['profit'] == {'before': None, 'after': '149.87'}
    saved = unit(engine, ident)
    assert (saved['status'], saved['sale_date'], saved['payout'], saved['platform'], saved['order_number']) == (
        'Sold', '11/15/2026', Decimal('150.00'), 'Private', None)
    assert set(saved['sheet_pending_fields'].split(',')) == {'status', 'sale_date', 'payout', 'platform'}
    undone = undo(edit, request_id)
    assert undone['after']['status'] == 'Pending' and unit(engine, ident)['payout'] is None


def test_sold_to_unsold_cancels_app_sale_keeps_evidence_and_undo_restores(flow):
    _, engine, _, ident, _, _ = flow
    sale_row = sell_direct(flow)
    edit = editor(flow)
    request_id, review, result = apply(edit, ident, {'status': 'Inventory'})
    assert 'Its app sale will be marked cancelled; the record is kept.' in review['warnings']
    assert review['profit'] == {'before': '1.37', 'after': None}
    saved = unit(engine, ident)
    assert (saved['status'], saved['sale_date'], saved['payout'], saved['platform']) == ('Inventory', None, None, None)
    with engine.connect() as connection:
        sale_after = connection.execute(select(app_sales)).mappings().one()
        journal = json.loads(connection.execute(select(activity_events.c.detail).where(
            activity_events.c.event_key == f'inventory-edit:{request_id}')).scalar_one())
        audits = {row.field for row in connection.execute(select(inventory_audit).where(
            inventory_audit.c.source == 'app_inventory_edit'))}
    assert sale_after['state'] == 'cancelled' and sale_after['net_received'] == sale_row['net_received']
    assert journal['before']['unit']['payout'] == '1.50' and journal['before']['unit']['platform'] == 'Direct'
    assert {'status', 'payout', 'sale_date', 'platform', 'app_sale.state'} <= audits
    undo(edit, request_id)
    with engine.connect() as connection:
        assert connection.execute(select(app_sales.c.state)).scalar_one() == 'sold'
    restored = unit(engine, ident)
    assert (restored['status'], restored['payout'], restored['platform']) == ('Sold', Decimal('1.50'), 'Direct')
    with engine.connect() as connection:
        assert connection.execute(select(app_sale_items.c.released_at)).scalar_one() is None


def test_cancelled_direct_sale_releases_unit_for_a_new_direct_sale(flow):
    _, engine, path, ident, sheet, _ = flow
    first = sell_direct(flow)
    edit = editor(flow)
    request_id, _, _ = apply(edit, ident, {'status': 'Inventory'})
    with engine.connect() as connection:
        item = connection.execute(select(app_sale_items)).mappings().one()
        stamp = unit(engine, ident)['updated_at']
    assert item['sale_id'] == first['sale_id'] and item['released_at'] == stamp
    assert mirror(flow)[0].sheet_synced
    sales = IsolatedDirectSales(engine=engine, scope='isolated_test', test_database_path=path,
                                sheet=sheet, listing_reader=FakeListingReader())
    request = DirectSaleRequest(ident, '2026-11-16T10:00:00-05:00', '3.00', net_received='2.50')
    reviewed = sales.review(owner='tester', sale=request)
    assert reviewed['preview']['ready_for_confirmation'] is True, reviewed['preview']
    second = sales.confirm(owner='tester', sale=request, request_id=uuid4().hex,
                           review_token=reviewed['review_token'])
    assert second['state'] == 'sold' and second['sale_id'] != first['sale_id']
    with engine.connect() as connection:
        items = {row['sale_id']: row['released_at'] for row in connection.execute(select(app_sale_items)).mappings()}
        states = dict(connection.execute(select(app_sales.c.sale_id, app_sales.c.state)).all())
    assert items == {first['sale_id']: stamp, second['sale_id']: None}
    assert states == {first['sale_id']: 'cancelled', second['sale_id']: 'sold'}
    assert unit(engine, ident)['payout'] == Decimal('2.50')
    # Current-sale lookups use the active item even with a released row present.
    with pytest.raises(ValueError, match='already synced'):
        sales.review_sheet_retry(owner='tester', inventory_id=ident)
    # The database refuses a second active sale item for the same unit.
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(update(app_sale_items).where(
            app_sale_items.c.sale_id == first['sale_id']).values(released_at=None))
    # Undo of the old cancellation must not reclaim a unit sold again.
    with pytest.raises(ValueError):
        edit.review_undo(owner='tester', request_id=request_id)


def test_shipped_unit_blocks_leaving_sold_but_allows_amount_corrections(flow):
    _, engine, _, ident, _, _ = flow
    sale_row = sell_direct(flow)
    pack(engine, ident, sale_id=sale_row['sale_id'], ship=True)
    edit = editor(flow)
    with pytest.raises(ValueError, match='Shipped — record a return first'):
        edit.review(owner='tester', inventory_id=ident, changes={'status': 'Inventory'})
    with pytest.raises(ValueError, match='own sale date'):
        edit.review(owner='tester', inventory_id=ident, changes={'sale_date': '2026-11-14'})
    request_id, review, _ = apply(edit, ident, {'payout': '2.00', 'total_cost': '0.50'})
    assert review['profit'] == {'before': '1.37', 'after': '1.50'}
    with engine.connect() as connection:
        sale_after = connection.execute(select(app_sales)).mappings().one()
    assert (sale_after['net_received'], sale_after['profit'], sale_after['state']) == ('2.00', '1.50', 'sold')
    assert sale_after['old_values_json'] == sale_row['old_values_json'], 'original sale evidence is kept'
    undo(edit, request_id)
    with engine.connect() as connection:
        sale_back = connection.execute(select(app_sales)).mappings().one()
    assert dict(sale_back) == dict(sale_row)


def test_packed_unit_allows_corrections_but_blocks_unavailable_status(flow):
    _, engine, _, ident, _, _ = flow
    pack(engine, ident)
    edit = editor(flow)
    for status_change in ({'status': 'Personal'},
                          {'status': 'Sold', 'sale_date': '2026-11-15', 'payout': '5.00', 'platform': 'Private'}):
        with pytest.raises(ValueError, match='Packed in a carton'):
            edit.review(owner='tester', inventory_id=ident, changes=status_change)
    apply(edit, ident, {'total_cost': '0.20', 'size': '10', 'purchase_date': '2026-10-30'})
    mark_synced(engine, ident)
    _, _, result = apply(edit, ident, {'status': 'Inventory'})
    assert result['after']['status'] == 'Inventory'


def test_cost_correction_profit_is_null_without_payout(flow):
    edit = editor(flow)
    review = edit.review(owner='tester', inventory_id=flow[3], changes={'total_cost': '0.20'})
    assert review['profit'] == {'before': None, 'after': None}
    assert review['unsafe_ask'] is None and review['requires_acknowledgement'] is False


# 4. Unsafe ask -------------------------------------------------------------------

def test_unsafe_ask_requires_acknowledgement_flags_and_undo_restores(flow):
    _, engine, _, ident, _, _ = flow
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(stockx_listing_id='L-1'))
    decision(engine, 'L-1', Decimal('140.00'))
    edit = editor(flow)
    lower = edit.review(owner='tester', inventory_id=ident, changes={'total_cost': '0.12'})
    assert lower['unsafe_ask'] is None
    changes = {'total_cost': '150.00'}
    review = edit.review(owner='tester', inventory_id=ident, changes=changes)
    assert review['requires_acknowledgement'] is True
    assert review['unsafe_ask'] == 'Floor CAD 150.00 needs an ask of CAD 176.00, above the current ask CAD 140.00.'
    assert review['repricer_flag'] == ASK_BELOW_FLOOR
    request_id = uuid4().hex
    with pytest.raises(ValueError, match='unsafe ask'):
        edit.confirm(owner='tester', inventory_id=ident, changes=changes, request_id=request_id,
                     review_token=review['review_token'])
    with pytest.raises(ValueError, match='unsafe ask'):
        edit.confirm(owner='tester', inventory_id=ident, changes=changes, request_id=request_id,
                     review_token=review['review_token'], acknowledge_unsafe_ask='true')
    result = edit.confirm(owner='tester', inventory_id=ident, changes=changes, request_id=request_id,
                          review_token=review['review_token'], acknowledge_unsafe_ask=True)
    assert result['acknowledged_unsafe_ask'] is True
    saved = unit(engine, ident)
    assert (saved['total_cost'], saved['repricer_blocked'], saved['repricer_block_reason'],
            saved['stockx_listing_id']) == (150.0, True, ASK_BELOW_FLOOR, 'L-1')
    assert saved['sheet_pending_fields'] == 'total_cost', 'the flag is not a Sheet field'
    undo(edit, request_id)
    restored = unit(engine, ident)
    assert (restored['repricer_blocked'], restored['repricer_block_reason'], restored['total_cost']) == (False, None, 0.13)


def test_unknown_or_uncertain_ask_is_reported_not_guessed(flow):
    _, engine, _, ident, _, _ = flow
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(stockx_listing_id='L-2'))
    edit = editor(flow)
    review = edit.review(owner='tester', inventory_id=ident, changes={'floor_override': '50.00'})
    assert review['unsafe_ask'].startswith('Current ask is unknown') and review['repricer_flag'] == ASK_UNVERIFIED
    decision(engine, 'L-2', Decimal('200.00'), live_status='uncertain', proposed=Decimal('60.00'))
    assert edit.review(owner='tester', inventory_id=ident, changes={'floor_override': '50.00'})['repricer_flag'] == ASK_UNVERIFIED
    decision(engine, 'L-2', Decimal('200.00'), live_status='confirmed', proposed=Decimal('80.00'),
             started='2026-11-16T21:00:00Z')
    assert edit.review(owner='tester', inventory_id=ident, changes={'floor_override': '50.00'})['unsafe_ask'] is None
    assert 'above the current ask CAD 80.00' in edit.review(
        owner='tester', inventory_id=ident, changes={'floor_override': '70.00'})['unsafe_ask']


def test_changed_ask_after_review_requires_a_fresh_review(flow):
    _, engine, _, ident, _, _ = flow
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(stockx_listing_id='L-3'))
    decision(engine, 'L-3', Decimal('500.00'))
    edit = editor(flow)
    changes = {'total_cost': '150.00'}
    review = edit.review(owner='tester', inventory_id=ident, changes=changes)
    assert review['unsafe_ask'] is None
    decision(engine, 'L-3', Decimal('100.00'), started='2026-11-16T21:00:00Z')
    with pytest.raises(ValueError, match='changed'):
        edit.confirm(owner='tester', inventory_id=ident, changes=changes, request_id=uuid4().hex,
                     review_token=review['review_token'], acknowledge_unsafe_ask=True)


def test_reconcile_keeps_the_app_ask_block(tmp_path):
    repository = InventoryRepository(tmp_path / 'inventory.db')
    ident = add_unit(repository, 1, 'Consigned')
    repository.apply_field_changes({ident: [FieldChange('repricer_blocked', False, True),
        FieldChange('repricer_block_reason', None, ASK_BELOW_FLOOR)]}, source='test')
    saved = repository.get(ident)
    headers = ['Location', 'Purchase Date', 'Item Type', 'Inventory ID', 'Status', 'Style Code',
               'Product Name', 'Size', 'Price Paid', 'Total Cost']
    row = [saved.location, saved.purchase_date, saved.item_type, ident, saved.status, saved.style_code,
           saved.product_name, saved.size, str(saved.price_paid), str(saved.total_cost)]
    result, changes = compute_reconcile([headers, row], {ident: saved})
    assert ident not in changes and result.blocked[0]['reason'] == ASK_BELOW_FLOOR
    row[9] = 'N/A'
    _, changes = compute_reconcile([headers, row], {ident: saved})
    reason = next(c.new_value for c in changes[ident] if c.field == 'repricer_block_reason')
    assert reason.endswith(ASK_BELOW_FLOOR) and not any(c.field == 'repricer_blocked' for c in changes[ident])


# 2. Linked-record consistency, verification and undo ------------------------------

def test_unexpected_linked_or_unit_change_rolls_back(flow, monkeypatch):
    _, engine, _, ident, _, _ = flow
    sell_direct(flow)
    edit = editor(flow)
    original = IsolatedInventoryEdits._snapshot
    for mutation, message in (
            (processed_stockx_orders.insert().values(order_number='stray'), 'linked record'),
            (update(inventory_units).where(inventory_units.c.inventory_id == ident).values(location='stray'), 'unit change')):
        calls = []
        def snapshot(connection, inventory_id, mutation=mutation, calls=calls):
            calls.append(1)
            if len(calls) == 2:
                connection.execute(mutation)
            return original(connection, inventory_id)
        review = edit.review(owner='tester', inventory_id=ident, changes={'payout': '2.00'})
        monkeypatch.setattr(IsolatedInventoryEdits, '_snapshot', staticmethod(snapshot))
        with pytest.raises(ValueError, match=message):
            edit.confirm(owner='tester', inventory_id=ident, changes={'payout': '2.00'},
                         request_id=uuid4().hex, review_token=review['review_token'])
        monkeypatch.setattr(IsolatedInventoryEdits, '_snapshot', staticmethod(original))
        with engine.connect() as connection:
            assert connection.execute(select(processed_stockx_orders)).all() == []
            assert connection.execute(select(app_sales.c.net_received)).scalar_one() == '1.50'
        assert unit(engine, ident)['location'] != 'stray'


def test_undo_rejects_after_linked_sale_or_carton_change(flow):
    _, engine, _, ident, _, _ = flow
    sell_direct(flow)
    edit = editor(flow)
    request_id, _, _ = apply(edit, ident, {'payout': '2.00'})
    with engine.begin() as connection:
        connection.execute(update(app_sales).values(mirror_state='needs_review'))
    with pytest.raises(ValueError, match='changed'):
        edit.review_undo(owner='tester', request_id=request_id)
    with engine.begin() as connection:
        connection.execute(update(app_sales).values(mirror_state='synced'))
    edit.review_undo(owner='tester', request_id=request_id)
    pack(engine, ident)
    with pytest.raises(ValueError, match='changed'):
        edit.review_undo(owner='tester', request_id=request_id)


def test_app_sale_awaiting_net_or_mismatch_fails_closed(flow):
    _, engine, _, ident, _, _ = flow
    sell_direct(flow)
    edit = editor(flow)
    with engine.begin() as connection:
        connection.execute(update(app_sales).values(profit='9.99'))
    with pytest.raises(ValueError, match='differ'):
        edit.review(owner='tester', inventory_id=ident, changes={'total_cost': '0.20'})
    with engine.begin() as connection:
        connection.execute(update(app_sales).values(profit='1.37', mirror_state='awaiting_net'))
    with pytest.raises(ValueError, match='net received'):
        edit.review(owner='tester', inventory_id=ident, changes={'status': 'Inventory'})
    review = edit.review(owner='tester', inventory_id=ident, changes={'location': 'Shelf B'})
    assert review['after']['location'] == 'Shelf B', 'unrelated fields stay editable'


def test_idempotent_request_ids_and_stale_review(flow):
    _, engine, _, ident, _, _ = flow
    edit = editor(flow)
    changes = {'status': 'Inventory'}
    request_id, _, result = apply(edit, ident, changes)
    assert edit.confirm(owner='tester', inventory_id=ident, changes=changes, request_id=request_id,
                        review_token='lost') == result
    with pytest.raises(ValueError, match='another action'):
        edit.confirm(owner='tester', inventory_id=ident, changes={'status': 'Personal'},
                     request_id=request_id, review_token='lost')
    assert edit.get_by_request_id(owner='tester', request_id=request_id) == result
    mark_synced(engine, ident)
    review = edit.review(owner='tester', inventory_id=ident, changes={'status': 'On Hold'})
    pack(engine, ident)
    with pytest.raises(ValueError, match='changed'):
        edit.confirm(owner='tester', inventory_id=ident, changes={'status': 'On Hold'},
                     request_id=uuid4().hex, review_token=review['review_token'])


def test_identity_changes_on_linked_units_need_separate_review(flow):
    _, engine, _, ident, _, _ = flow
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(
            status='Sold', sale_date='07/01/2026', payout=Decimal('10.00'), platform='StockX', order_number='02-X'))
    with pytest.raises(ValueError, match='listing, order or scan'):
        editor(flow).review(owner='tester', inventory_id=ident, changes={'size': '10'})


# 5. Imported StockX orders ---------------------------------------------------------

def imported(tmp_path):
    repository = InventoryRepository(tmp_path / 'inventory.db')
    engine = create_engine(f"sqlite:///{repository.database_path.as_posix()}")
    edit = IsolatedInventoryEdits(engine=engine, scope='isolated_test', test_database_path=repository.database_path)
    return repository, engine, edit


def test_order_resync_cannot_overwrite_a_corrected_imported_sale(tmp_path):
    repository, engine, edit = imported(tmp_path)
    ident = add_unit(repository, 1, 'Consigned')
    sheet = sheet_from(repository)
    run_order_sync(repository, sheet, [sale('02-AAA')])
    assert repository.get(ident).payout == Decimal('120.55')
    _, review, _ = apply(edit, ident, {'payout': '118.00'})
    assert 'The StockX order stays unchanged; only business records and the Sheet change.' in review['warnings']
    result = run_order_sync(repository, sheet, [sale('02-AAA')])
    assert result.already_processed == ['02-AAA'] and result.updated == []
    assert repository.get(ident).payout == Decimal('118.00')
    engine.dispose()


def test_unselling_a_legacy_imported_order_records_it_as_processed(tmp_path):
    repository, engine, edit = imported(tmp_path)
    ident = add_unit(repository, 1, 'Consigned')
    # A legacy sale recorded on the unit without a processed-order row.
    repository.apply_field_changes({ident: [FieldChange('status', 'Consigned', 'Sold'),
        FieldChange('sale_date', None, '07/01/2026'), FieldChange('payout', None, Decimal('120.55')),
        FieldChange('platform', None, 'StockX Flex'), FieldChange('order_number', None, '02-BBB')]}, source='test')
    assert ProcessedOrderRepository(repository.database_path).list_order_numbers() == set()
    request_id, _, result = apply(edit, ident, {'status': 'Consigned'})
    assert result['processed_added'] == '02-BBB'
    assert ProcessedOrderRepository(repository.database_path).list_order_numbers() == {'02-BBB'}
    sync = run_order_sync(repository, sheet_from(repository), [sale('02-BBB')])
    assert sync.already_processed == ['02-BBB'] and sync.updated == []
    saved = repository.get(ident)
    assert (saved.status, saved.payout, saved.order_number) == ('Consigned', None, None)
    mark_synced(engine, ident)
    undo(edit, request_id)
    back = repository.get(ident)
    assert (back.status, back.order_number, back.payout) == ('Sold', '02-BBB', Decimal('120.55'))
    engine.dispose()


# 3. Copied-Sheet mirror: formula vs manual cost cells -----------------------------

def mirror(flow):
    repo, _, path, ident, sheet, _ = flow
    adapter = CopiedSheetRetry(engine=repo.engine, scope='isolated_test', test_database_path=path, sheet=sheet)
    return adapter.run_reviewed(ident, adapter.review_snapshot(ident), uuid4().hex)


def columns(sheet):
    return {name: index for index, name in enumerate(sheet.get_all_values()[0])}


def test_mirror_writes_manual_cost_and_keeps_or_overrides_formulas(flow):
    _, engine, _, ident, sheet, _ = flow
    col = columns(sheet)
    edit = editor(flow)
    before = sheet.get_all_values()
    apply(edit, ident, {'total_cost': '0.20'})
    assert mirror(flow)[0].sheet_synced
    expected = [row[:] for row in before]
    expected[1][col['Total Cost']] = '0.20'
    assert sheet.get_all_values() == expected, 'manual cell rewritten for this ID only'
    with sheet._lock:
        sheet._rows[1][col['Total Cost']] = '=I2*1.13'
        sheet._rows[1][col['Profit']] = '=N2-J2'
    apply(edit, ident, {'price_paid': '1.00', 'total_cost': '1.13'})
    mirror(flow)
    row = sheet.get_all_values()[1]
    assert (row[col['Price Paid']], row[col['Total Cost']], row[col['Profit']]) == ('1.00', '=I2*1.13', '=N2-J2')
    apply(edit, ident, {'total_cost': '1.05'})
    mirror(flow)
    row = sheet.get_all_values()[1]
    assert (row[col['Total Cost']], row[col['Profit']]) == ('1.05', '=N2-J2'), 'a 5%/receipt cost overrides the formula'
    assert unit(engine, ident)['sheet_sync_status'] == 'synced'


def test_mirror_rewrites_manual_profit_for_sold_corrections(flow):
    _, engine, _, ident, sheet, _ = flow
    col = columns(sheet)
    edit = editor(flow)
    apply(edit, ident, {'status': 'Sold', 'sale_date': '2026-11-15', 'payout': '150.00', 'platform': 'Private'})
    mirror(flow)
    row = sheet.get_all_values()[1]
    assert (row[col['Status']], row[col['Sale Date']], row[col['Payout']], row[col['Platform']]) == (
        'Sold', '11/15/2026', '150.00', 'Private')
    with sheet._lock:
        sheet._rows[1][col['Profit']] = '149.87'
    apply(edit, ident, {'total_cost': '0.50'})
    mirror(flow)
    assert sheet.get_all_values()[1][col['Profit']] == '149.50'
    request_id, _, _ = apply(edit, ident, {'status': 'Inventory'})
    mirror(flow)
    row = sheet.get_all_values()[1]
    assert (row[col['Status']], row[col['Payout']], row[col['Profit']]) == ('Inventory', '', ''), 'unknown profit is blank, never 0'


# 6. Listing evidence adapter -------------------------------------------------------

class Reply:
    def __init__(self, body, status=200):
        self.status_code, self._body, self.text = status, body, 'private provider body'

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def listing_body(**overrides):
    body = {'listingId': 'L-1', 'status': 'INACTIVE', 'amount': '140', 'currencyCode': 'CAD',
            'inventoryType': 'STANDARD', 'createdAt': '2026-11-01T10:00:00Z', 'updatedAt': '2026-11-16T10:00:00Z'}
    body.update(overrides)
    return body


def evidence(reply):
    calls = []
    def get(url, headers=None, params=None, max_attempts=None):
        calls.append((url, headers, params, max_attempts))
        if isinstance(reply, Exception):
            raise reply
        return reply
    return StockxListingEvidence(get=get, headers=lambda: {'Authorization': 'test-only'}), calls


NOW = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)


def test_listing_evidence_validates_one_exact_cad_get():
    adapter, calls = evidence(Reply(listing_body()))
    snap = adapter.read_get('INV-000001', 'L-1', NOW)
    assert (snap.state, snap.verification.observed_status, snap.verification.source) == (
        'inactive', 'INACTIVE', 'stockx_authenticated_get')
    assert len(calls) == 1 and calls[0][0].endswith('/selling/listings/L-1') and calls[0][3] == 1
    assert adapter.requests_made == 1
    active, _ = evidence(Reply(listing_body(status='ACTIVE')))
    read = active.read('L-1', NOW)
    assert active.read_get('INV-000001', 'L-1', NOW).verification is None
    assert (read.amount, read.inventory_type) == (Decimal('140.00'), 'STANDARD')


@pytest.mark.parametrize('reply', [
    Reply(listing_body(listingId='L-2')), Reply(listing_body(currencyCode='USD')),
    Reply(listing_body(updatedAt=None)), Reply(listing_body(updatedAt='2026-11-16T10:00:00')),
    Reply(listing_body(updatedAt=(NOW + timedelta(hours=1)).isoformat())),
    Reply(listing_body(createdAt='2026-11-17T10:00:00Z', updatedAt='2026-11-16T10:00:00Z')),
    Reply(listing_body(status='DELETED')), Reply(listing_body(status='inactive')),
    Reply(listing_body(inventoryType='DIRECT')), Reply(listing_body(amount=None)),
    Reply(listing_body(), status=500), Reply(ValueError('not json')), Reply(['not', 'a', 'dict']),
    ConnectionError('offline'),
])
def test_listing_evidence_doubt_is_unknown_never_inactive(reply):
    adapter, calls = evidence(reply)
    snap = adapter.read_get('INV-000001', 'L-1', NOW)
    assert (snap.state, snap.verification) == ('unknown', None)
    assert len(calls) <= 1


def test_listing_evidence_rejects_bad_ids_without_a_request_and_needs_injected_callables():
    adapter, calls = evidence(Reply(listing_body()))
    assert adapter.read_get('INV-000001', '../orders', NOW).state == 'unknown' and calls == []
    with pytest.raises(ValueError):
        StockxListingEvidence(get=None, headers=lambda: {})


def test_lifecycle_accepts_the_validated_adapter_only(flow):
    _, engine, path, ident, sheet, _ = flow
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(stockx_listing_id='L-1'))
    now = datetime.now(timezone.utc)
    adapter, calls = evidence(Reply(listing_body(updatedAt=(now - timedelta(minutes=1)).isoformat())))
    service = IsolatedInventoryLifecycle(engine=engine, scope='isolated_test', test_database_path=path,
                                         sheet=sheet, listing_reader=adapter)
    assert service.recheck(owner='tester', inventory_id=ident)['listing_state'] == 'inactive'
    assert len(calls) == 1

    class OtherReader(FakeListingReader):
        pass
    with pytest.raises(ValueError):
        IsolatedInventoryLifecycle(engine=engine, scope='isolated_test', test_database_path=path,
                                   sheet=sheet, listing_reader=OtherReader())


# 7. Routes ---------------------------------------------------------------------------

def test_routes_expose_statuses_and_pass_explicit_acknowledgement(flow):
    import time
    from flask import Flask
    from mobile_app.inventory_edit_routes import register_inventory_edits
    _, engine, _, ident, _, _ = flow
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(stockx_listing_id='L-9'))
    app = Flask(__name__)
    app.secret_key = 'test-only'
    register_inventory_edits(app, controller=editor(flow))
    client, origin = app.test_client(), 'https://test.example'
    with client.session_transaction(base_url=origin) as session:
        session['authenticated_at'] = time.time()
    config = client.get('/api/inventory-edits/config', base_url=origin, headers={'X-Scan-Request': '1'}).json
    assert config['statuses'] == ['Pending', 'Inventory', 'Consigned', 'On Hold', 'Personal', 'Sold']
    assert config['sale_fields'] == ['sale_date', 'payout', 'platform', 'order_number']
    headers = {'X-Scan-Request': '1', 'Origin': origin, 'X-CSRF-Token': config['csrf_token']}
    body = {'scope': 'isolated_test', 'inventory_id': ident, 'changes': {'total_cost': '90.00'}}
    review = client.post('/api/inventory-edits/review', base_url=origin, headers=headers, json=body).json
    assert review['requires_acknowledgement'] is True
    confirm = {**body, 'request_id': uuid4().hex, 'review_token': review['review_token']}
    refused = client.post('/api/inventory-edits/confirm', base_url=origin, headers=headers, json=confirm)
    assert refused.status_code == 409 and 'unsafe ask' in refused.json['error']
    extra = client.post('/api/inventory-edits/confirm', base_url=origin, headers=headers, json={**confirm, 'other': 1})
    assert extra.status_code == 400
    saved = client.post('/api/inventory-edits/confirm', base_url=origin, headers=headers,
                        json={**confirm, 'acknowledge_unsafe_ask': True})
    assert saved.status_code == 200 and saved.json['acknowledged_unsafe_ask'] is True
    assert unit(engine, ident)['repricer_block_reason'] == ASK_UNVERIFIED
