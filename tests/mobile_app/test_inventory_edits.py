from uuid import uuid4

import pytest
from sqlalchemy import select, update

from mobile_app.inventory_edits import IsolatedInventoryEdits, pending_sheet_before
from services.database_tables import inventory_units, inventory_audit
from tests.mobile_app.test_isolated_receiving import flow


def editor(flow):
    _, engine, path, _, _, _ = flow
    return IsolatedInventoryEdits(engine=engine, scope='isolated_test', test_database_path=path)


def test_identity_review_warns_about_cleared_catalog_and_money_noop_is_rejected(flow):
    _, engine, _, ident, _, _ = flow
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(
            stockx_product_id='saved-product', stockx_variant_id='saved-variant'))
    edit = editor(flow)
    review = edit.review(owner='tester', inventory_id=ident, changes={'size': '10'})
    assert review['warnings'] == ['Catalog match will be cleared.']
    with engine.connect() as connection:
        old = connection.execute(select(inventory_units).where(inventory_units.c.inventory_id == ident)).mappings().one()
    with pytest.raises(ValueError, match='No inventory values changed'):
        edit.review(owner='tester', inventory_id=ident, changes={'total_cost': format(old['total_cost'], '.2f')})


def test_edit_retry_and_undo(flow):
    _, engine, _, ident, sheet, _ = flow
    edit = editor(flow)
    changes = {'product_name': 'New name', 'price_paid': '1.25'}
    review = edit.review(owner='tester', inventory_id=ident, changes=changes)
    request_id = uuid4().hex
    result = edit.confirm(owner='tester', inventory_id=ident, changes=changes,
                          request_id=request_id, review_token=review['review_token'])
    assert result['mirror_state'] == 'pending'
    assert result['after']['product_name'] == 'New name'
    assert edit.confirm(owner='tester', inventory_id=ident, changes=changes,
                        request_id=request_id, review_token='lost') == result
    with engine.connect() as connection:
        assert pending_sheet_before(connection, ident)['product_name'] == result['before']['product_name']
        assert connection.execute(select(inventory_audit).where(inventory_audit.c.source == 'app_inventory_edit')).first()
    assert sheet.get_all_values()[1] != []
    undo = edit.review_undo(owner='tester', request_id=request_id)
    undone = edit.confirm_undo(owner='tester', request_id=request_id,
        undo_request_id=uuid4().hex, review_token=undo['review_token'])
    assert undone['after']['product_name'] == result['before']['product_name']
    with engine.connect() as connection:
        assert pending_sheet_before(connection, ident) is None
    with pytest.raises(ValueError, match='later'):
        edit.review_undo(owner='tester', request_id=request_id)


def test_stale_review_and_stale_undo_fail_closed(flow):
    _, engine, _, ident, _, _ = flow
    edit = editor(flow)
    changes = {'size': '10'}
    review = edit.review(owner='tester', inventory_id=ident, changes=changes)
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(location='other'))
    with pytest.raises(ValueError, match='changed'):
        edit.confirm(owner='tester', inventory_id=ident, changes=changes,
                     request_id=uuid4().hex, review_token=review['review_token'])
    review = edit.review(owner='tester', inventory_id=ident, changes=changes)
    request_id = uuid4().hex
    edit.confirm(owner='tester', inventory_id=ident, changes=changes,
                 request_id=request_id, review_token=review['review_token'])
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(location='again'))
    with pytest.raises(ValueError, match='changed'):
        edit.review_undo(owner='tester', request_id=request_id)
    with engine.connect() as connection, pytest.raises(ValueError, match='changed'):
        pending_sheet_before(connection, ident)


@pytest.mark.parametrize('changes', [{'price_paid': '0'}, {'total_cost': 'NaN'},
                                      {'status': 'Sold'}, {'floor_override': '-1'}])
def test_invalid_changes_fail(flow, changes):
    with pytest.raises(ValueError):
        editor(flow).review(owner='tester', inventory_id=flow[3], changes=changes)


def test_listing_and_wrong_database_fail(flow, tmp_path):
    _, engine, _, ident, _, _ = flow
    with pytest.raises(ValueError):
        IsolatedInventoryEdits(engine=engine, scope='isolated_test', test_database_path=tmp_path / 'wrong')
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(stockx_listing_id='listing'))
    with pytest.raises(ValueError, match='listing'):
        editor(flow).review(owner='tester', inventory_id=ident, changes={'size': '10'})



def test_undo_after_mirror_queues_reverse_and_preserves_sync_row(flow):
    _, engine, _, ident, _, _ = flow
    edit = editor(flow)
    changes = {'price_paid': '1.25', 'size': '10'}
    request_id = uuid4().hex
    review = edit.review(owner='tester', inventory_id=ident, changes=changes)
    edit.confirm(owner='tester', inventory_id=ident, changes=changes,
                 request_id=request_id, review_token=review['review_token'])
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(
            sheet_sync_status='synced', sheet_pending_fields=None, sheet_row=42,
            sheet_synced_at='2026-11-16T00:00:00Z', updated_at='2026-11-16T00:00:00Z'))
    undo = edit.review_undo(owner='tester', request_id=request_id)
    result = edit.confirm_undo(owner='tester', request_id=request_id,
                              undo_request_id=uuid4().hex, review_token=undo['review_token'])
    assert result['mirror_state'] == 'pending'
    with engine.connect() as connection:
        unit = connection.execute(select(inventory_units).where(inventory_units.c.inventory_id == ident)).mappings().one()
        assert unit['sheet_row'] == 42
        assert unit['sheet_sync_status'] == 'pending'
        assert set(unit['sheet_pending_fields'].split(',')) == set(changes)
        baseline = pending_sheet_before(connection, ident)
        assert baseline['size'] == '10' and baseline['price_paid'] == 1.25
    with pytest.raises(ValueError, match='later'):
        edit.review_undo(owner='tester', request_id=request_id)


def test_synced_edit_with_changed_cost_cannot_be_undone(flow):
    _, engine, _, ident, _, _ = flow
    edit = editor(flow)
    changes = {'size': '10'}
    request_id = uuid4().hex
    review = edit.review(owner='tester', inventory_id=ident, changes=changes)
    edit.confirm(owner='tester', inventory_id=ident, changes=changes,
                 request_id=request_id, review_token=review['review_token'])
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(
            sheet_sync_status='synced', sheet_pending_fields=None, total_cost=99))
    with pytest.raises(ValueError, match='changed'):
        edit.review_undo(owner='tester', request_id=request_id)



def test_synced_edit_with_new_linked_record_cannot_be_undone(flow):
    from services.database_tables import packing_cartons, packing_items
    _, engine, _, ident, _, _ = flow
    edit = editor(flow)
    changes = {'size': '10'}
    request_id = uuid4().hex
    review = edit.review(owner='tester', inventory_id=ident, changes=changes)
    edit.confirm(owner='tester', inventory_id=ident, changes=changes,
                 request_id=request_id, review_token=review['review_token'])
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(
            sheet_sync_status='synced', sheet_pending_fields=None))
        connection.execute(packing_cartons.insert().values(carton_id='carton', create_request_id=uuid4().hex,
            owner='tester', label='Box', state='open', created_at='2026-11-16'))
        connection.execute(packing_items.insert().values(assignment_id='assignment', carton_id='carton',
            inventory_id=ident, pack_request_id=uuid4().hex, owner='tester', state='packed',
            packed_at='2026-11-16'))
    with pytest.raises(ValueError, match='changed'):
        edit.review_undo(owner='tester', request_id=request_id)
