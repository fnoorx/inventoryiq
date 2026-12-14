from uuid import uuid4
import pytest
from sqlalchemy import select, update
from mobile_app.direct_sales import FakeListingReader
from mobile_app.inventory_lifecycle import IsolatedInventoryLifecycle, validate_lifecycle_copy
from services.database_tables import inventory_units
from tests.mobile_app.test_isolated_receiving import flow


def lifecycle(flow, reader=None):
    _, engine, path, _, sheet, _ = flow
    return IsolatedInventoryLifecycle(engine=engine, scope='isolated_test', test_database_path=path,
                                      sheet=sheet, listing_reader=reader or FakeListingReader())


def act(service, ident, operation, proof=None):
    review = service.review(owner='tester', inventory_id=ident, operation=operation, listing_proof=proof)
    req = uuid4().hex
    result = service.confirm(owner='tester', inventory_id=ident, operation=operation,
                             request_id=req, review_token=review['review_token'])
    return req, result


def test_delete_restore_and_idempotency(flow):
    _, engine, _, ident, sheet, _ = flow
    original = sheet.get_all_values()
    service = lifecycle(flow)
    req, result = act(service, ident, 'delete')
    assert result['status'] == 'Deleted' and result['mirror_state'] == 'synced'
    assert len(sheet.get_all_values()) == len(original) - 1
    assert service.confirm(owner='tester', inventory_id=ident, operation='delete', request_id=req, review_token='lost') == result
    with engine.connect() as connection:
        assert validate_lifecycle_copy(connection, ident, sheet.get_all_values())
        assert connection.execute(select(inventory_units.c.repricer_blocked).where(inventory_units.c.inventory_id == ident)).scalar_one()
    _, restored = act(service, ident, 'restore')
    assert restored['status'] == 'Pending' and restored['mirror_state'] == 'synced'
    assert sheet.get_all_values() == original


def test_delete_restore_without_reference_header_accepts_formatted_money_and_date(flow):
    _, engine, _, ident, sheet, _ = flow
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident)
                           .values(receipt_reference=''))
    with sheet._lock:
        reference = sheet._rows[0].index('Receipt Reference')
        for row in sheet._rows:
            row.pop(reference)
        sheet._rows[1][2] = '11/01/2026'
        sheet._rows[1][8:10] = ['$0.10', '$0.13']
    original = sheet.get_all_values()
    service = lifecycle(flow)
    _, deleted = act(service, ident, 'delete')
    assert deleted['mirror_state'] == 'synced'
    _, restored = act(service, ident, 'restore')
    assert restored['mirror_state'] == 'synced'
    assert sheet.get_all_values() == original


def test_delete_without_reference_header_rejects_nonblank_reference(flow):
    _, _, _, ident, sheet, _ = flow
    with sheet._lock:
        reference = sheet._rows[0].index('Receipt Reference')
        for row in sheet._rows:
            row.pop(reference)
    original = sheet.get_all_values()
    with pytest.raises(ValueError, match='no receipt reference column'):
        lifecycle(flow).review(owner='tester', inventory_id=ident, operation='delete')
    assert sheet.get_all_values() == original


def test_stale_review_rejected(flow):
    _, engine, _, ident, _, _ = flow
    service = lifecycle(flow)
    review = service.review(owner='tester', inventory_id=ident, operation='delete')
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(location='changed'))
    with pytest.raises(ValueError, match='changed'):
        service.confirm(owner='tester', inventory_id=ident, operation='delete', request_id=uuid4().hex,
                        review_token=review['review_token'])


def test_failed_mirror_retry_and_unexpected_tab(flow, monkeypatch):
    _, _, _, ident, sheet, _ = flow
    service = lifecycle(flow)
    replace = sheet.replace_reviewed
    monkeypatch.setattr(sheet, 'replace_reviewed', lambda *_: (_ for _ in ()).throw(RuntimeError('offline')))
    _, result = act(service, ident, 'delete')
    assert result['mirror_state'] == 'pending'
    monkeypatch.setattr(sheet, 'replace_reviewed', replace)
    original = sheet.get_all_values()
    with sheet._lock:
        sheet._rows[1][1] = 'changed'
    with pytest.raises(ValueError, match='changed'):
        service.review(owner='tester', inventory_id=ident, operation='retry')
    with sheet._lock:
        sheet._rows = original
    _, retry = act(service, ident, 'retry')
    assert retry['mirror_state'] == 'synced'


def test_listing_recheck_and_final_inactive_check(flow):
    _, engine, _, ident, _, _ = flow
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(stockx_listing_id='listing'))
    reader = FakeListingReader({'listing': 'inactive'})
    service = lifecycle(flow, reader)
    with pytest.raises(ValueError):
        service.review(owner='tester', inventory_id=ident, operation='delete')
    proof = service.recheck(owner='tester', inventory_id=ident)['listing_proof']
    review = service.review(owner='tester', inventory_id=ident, operation='delete', listing_proof=proof)
    reader.statuses['listing'] = 'active'
    with pytest.raises(ValueError, match='inactive'):
        service.confirm(owner='tester', inventory_id=ident, operation='delete', request_id=uuid4().hex,
                        review_token=review['review_token'])


def test_delete_rejects_wrong_copied_identity_and_zero_payout(flow):
    _, engine, _, ident, sheet, _ = flow
    service = lifecycle(flow)
    original = sheet.get_all_values()
    with sheet._lock:
        sheet._rows[1][6] = 'Different shoe'
    with pytest.raises(ValueError, match='conflicts'):
        service.review(owner='tester', inventory_id=ident, operation='delete')
    with sheet._lock:
        sheet._rows = original
    with engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(payout=0))
    with pytest.raises(ValueError, match='sale'):
        service.review(owner='tester', inventory_id=ident, operation='delete')


def test_unit_changed_during_sheet_mirror_stays_pending(flow, monkeypatch):
    _, engine, _, ident, sheet, _ = flow
    service = lifecycle(flow)
    original_replace = sheet.replace_reviewed
    def mutate_then_replace(before, after):
        original_replace(before, after)
        with engine.begin() as connection:
            connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ident).values(location='changed'))
    monkeypatch.setattr(sheet, 'replace_reviewed', mutate_then_replace)
    _, result = act(service, ident, 'delete')
    assert result['mirror_state'] == 'pending'
    with pytest.raises(ValueError, match='unchanged'):
        service.review(owner='tester', inventory_id=ident, operation='retry')


def test_restore_after_other_row_removed_appends(flow):
    from services.phone_inventory import normalize_purchase
    from mobile_app.isolated_sheet_intake import IsolatedSheetIntake
    repo, engine, path, first, sheet, _ = flow
    purchase = normalize_purchase({'request_id': str(uuid4()), 'product_name': 'Second shoe',
        'style_code': 'TEST-2', 'size': '10', 'item_type': 'Footwear', 'retailer': 'Test',
        'location': 'Test shelf', 'purchase_date': '2026-11-01', 'price_paid': '2.00',
        'total_cost': '2.26', 'currency': 'CAD', 'quantity': 1, 'receipt_reference': ''})
    reviewed = repo.review(purchase)
    ids, _ = repo.confirm(purchase, reviewed['snapshot'])
    second = ids[0]
    intake = IsolatedSheetIntake(repository=repo, scope='isolated_test', test_database_path=path, sheet=sheet)
    assert intake.mirror_purchase(purchase['request_id'])[0]['state'] == 'synced'
    service = lifecycle(flow)
    act(service, second, 'delete')
    act(service, first, 'delete')
    _, restored = act(service, second, 'restore')
    assert restored['mirror_state'] == 'synced'
    assert len(sheet.get_all_values()) == 2
    assert sheet.get_all_values()[1][0] == second


def test_delete_checks_money_and_optional_sale_date(flow):
    _, _, _, ident, sheet, _ = flow
    service = lifecycle(flow)
    original = sheet.get_all_values()
    with sheet._lock:
        sheet._rows[1][9] = '9.99'
    with pytest.raises(ValueError, match='conflicts'):
        service.review(owner='tester', inventory_id=ident, operation='delete')
    with sheet._lock:
        sheet._rows = [row[:] for row in original]
        sheet._rows[1][11] = 'not a date'
    with pytest.raises(ValueError, match='conflicts'):
        service.review(owner='tester', inventory_id=ident, operation='delete')
