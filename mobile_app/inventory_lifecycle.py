"""Reviewed lifecycle actions for an explicitly isolated inventory."""
from datetime import datetime, timezone
import json
from decimal import Decimal, InvalidOperation
import secrets
import threading

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import select, update

from mobile_app.direct_sales import (CopiedSalesSheet, FakeListingReader, IsolatedDirectSales,
    _hash, _now, _owner, _uuid4)
from mobile_app.inventory_edits import IsolatedInventoryEdits, _public_unit, SYNC_FIELDS
from mobile_app.isolated_receiving import _id
from mobile_app.listing_evidence import StockxListingEvidence
from mobile_app.isolated_sheet_intake import FIELDS as PURCHASE_FIELDS, IsolatedSheetIntake
from mobile_app.workflow_storage import SHARED_SCOPES, begin_workflow_write, validate_copied_workflow_sheet
from services.sheet_unit_writer import shows_value
from services.inventory_service import parse_sheet_money, parse_sheet_date
from services.activity_events import record_activity
from services.database_tables import activity_events, inventory_units
from services.inventory_repository import utc_now
from services.sheets import resolve_sheet_columns

REVIEW_SECONDS = 600


class IsolatedInventoryLifecycle:
    def __init__(self, *, engine, scope, test_database_path, sheet, listing_reader, now=None):
        # Reuse the strict explicit file and provider validation; it never starts a DB.
        # The validated evidence adapter is checked by exact type below instead.
        IsolatedDirectSales(engine=engine, scope=scope, test_database_path=test_database_path,
                            sheet=sheet, now=now, listing_reader=FakeListingReader()
                            if type(listing_reader) is StockxListingEvidence and scope != 'business'
                            else listing_reader)
        validate_copied_workflow_sheet(sheet, scope)
        if type(listing_reader) not in (FakeListingReader, StockxListingEvidence):
            raise ValueError('Supply exact Sheet and fake listing readers.')
        if scope == 'business_rehearsal' and type(listing_reader) is not FakeListingReader:
            raise ValueError('Rehearsal requires a fake listing reader.')
        if scope == 'business' and type(listing_reader) is not StockxListingEvidence:
            raise ValueError('Business deletes require verified StockX listing reads.')
        self.engine, self.sheet, self.listing_reader = engine, sheet, listing_reader
        self.scope = scope
        self.clock = now or (lambda: datetime.now(timezone.utc))
        self._signer = URLSafeTimedSerializer(secrets.token_bytes(32), salt='isolated-inventory-lifecycle')
        self._lock = threading.RLock()

    def _load(self, token):
        try:
            if not isinstance(token, str) or len(token) > 6000:
                raise BadSignature('invalid')
            return self._signer.loads(token, max_age=REVIEW_SECONDS)
        except (BadSignature, SignatureExpired):
            raise ValueError('Review this action again.') from None

    def _listing(self, inventory_id, listing_id):
        try:
            now = _now(self.clock)
            result = self.listing_reader.read_get(inventory_id, listing_id, now)
            proof = result.verification
            if (result.inventory_id != inventory_id or result.listing_id != listing_id
                    or result.state != 'inactive' or proof is None
                    or proof.inventory_id != inventory_id or proof.listing_id != listing_id
                    or proof.observed_status != 'INACTIVE' or proof.source != 'stockx_authenticated_get'):
                raise ValueError
            observed = datetime.fromisoformat(proof.observed_at)
            age = (now - observed).total_seconds()
            if not 0 <= age <= 60:
                raise ValueError
        except Exception:
            raise ValueError('The linked listing needs a fresh inactive recheck.') from None
        return now.isoformat()

    def recheck(self, *, owner, inventory_id):
        owner, inventory_id = _owner(owner), _id(inventory_id)
        with self.engine.connect() as connection:
            snapshot = IsolatedInventoryEdits._snapshot(connection, inventory_id)
        listing = snapshot['unit']['stockx_listing_id']
        if not listing:
            raise ValueError('This unit has no linked listing.')
        stamp = self._listing(inventory_id, listing)
        return {'scope': self.scope, 'inventory_id': inventory_id, 'listing_state': 'inactive',
                'listing_proof': self._signer.dumps({'owner': owner, 'inventory_id': inventory_id,
                                                     'listing_id': listing, 'observed_at': stamp})}

    def _proof(self, owner, inventory_id, listing, token):
        if not listing:
            return
        proof = self._load(token)
        try:
            age = (_now(self.clock) - datetime.fromisoformat(proof['observed_at'])).total_seconds()
            if (proof['owner'] != owner or proof['inventory_id'] != inventory_id
                    or proof['listing_id'] != listing or not 0 <= age <= 60):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise ValueError('The linked listing needs a fresh inactive recheck.') from None

    @staticmethod
    def _saved(connection, request_id):
        detail = connection.execute(select(activity_events.c.detail).where(
            activity_events.c.event_key == f'inventory-lifecycle:{request_id}')).scalar_one_or_none()
        return json.loads(detail) if detail else None

    @staticmethod
    def _latest(connection, inventory_id):
        rows = connection.execute(select(activity_events.c.detail).where(
            activity_events.c.kind == 'inventory.lifecycle_journal').order_by(activity_events.c.id.desc())).scalars()
        for detail in rows:
            data = json.loads(detail)
            if data['inventory_id'] == inventory_id and data['operation'] in ('delete', 'restore'):
                return data
        return None

    @staticmethod
    def _eligible(snapshot):
        unit = snapshot['unit']
        if unit['status'] not in ('Pending', 'Inventory', 'Consigned', 'On Hold', 'Personal') or unit['identity_hold']:
            raise ValueError('This unit is not eligible for deletion.')
        if (any(unit[k] for k in ('order_number', 'sale_date', 'platform'))
                or unit['payout'] is not None or any(snapshot['linked'].values())):
            raise ValueError('Linked sale, scan, packing or shipment records require separate review.')
        if unit['sheet_pending_fields'] or unit['sheet_sync_status'] != 'synced':
            raise ValueError('Resolve the pending Sheet sync first.')

    @staticmethod
    def _row(tab, inventory_id):
        col = resolve_sheet_columns(tab[0], required=('inventory_id',))['inventory_id'] - 1
        matches = [i for i, row in enumerate(tab[1:], 1)
                   if len(row) > col and row[col].strip().upper() == inventory_id]
        return matches

    def _plan(self, connection, inventory_id, operation):
        snap = IsolatedInventoryEdits._snapshot(connection, inventory_id)
        tab = self.sheet.get_all_values()
        CopiedSalesSheet._validate(tab)
        latest = self._latest(connection, inventory_id)
        if operation == 'delete':
            self._eligible(snap)
            positions = self._row(tab, inventory_id)
            if len(positions) != 1:
                raise ValueError('Sheet must contain exactly one matching ID.')
            pos = positions[0]
            expected = IsolatedSheetIntake._expected(snap['unit'])
            columns = resolve_sheet_columns(tab[0], required=tuple(
                field for field in PURCHASE_FIELDS if field != 'receipt_reference'))
            if 'receipt_reference' not in columns and expected['receipt_reference'].strip():
                raise ValueError('Sheet has no receipt reference column for this unit.')
            row = tab[pos]
            for field in (*PURCHASE_FIELDS, 'floor_override', 'stockx_listing_id',
                          'order_number', 'sale_date', 'platform', 'payout'):
                if field not in columns:
                    continue
                shown = row[columns[field] - 1] if len(row) >= columns[field] else ''
                value = expected[field] if field in expected else snap['unit'][field]
                if field in ('price_paid', 'total_cost', 'floor_override', 'payout'):
                    try:
                        matches = parse_sheet_money(shown) == (Decimal(str(value)) if value is not None and value != '' else None)
                    except (ValueError, InvalidOperation):
                        matches = False
                elif field in ('purchase_date', 'sale_date'):
                    parsed = parse_sheet_date(shown)
                    matches = (not shown.strip() if not value else parsed is not None and parsed == parse_sheet_date(value))
                else:
                    matches = shows_value(field, shown, value)
                if not matches:
                    raise ValueError('Sheet row conflicts with the unit.')
            intended = tab[:pos] + tab[pos+1:]
            info = {'row': tab[pos], 'position': pos, 'headers': tab[0]}
            if self.scope == 'business':
                # The live row's formulas, so Restore can put it back exactly.
                info['formulas'] = self.sheet.row_formulas(pos + 1)
            return snap, tab, intended, info
        if operation == 'restore':
            if not latest or latest['operation'] != 'delete' or snap['unit']['status'] != 'Deleted':
                raise ValueError('No deleted unit is available to restore.')
            if snap['unit']['sheet_pending_fields'] or snap['unit']['sheet_sync_status'] != 'synced':
                raise ValueError('Resolve the pending Sheet sync first.')
            if (snap['linked'] != latest['after']['linked'] or any(
                    snap['unit'][k] != v for k, v in latest['after']['unit'].items() if k not in SYNC_FIELDS)):
                raise ValueError('The deleted unit or linked records changed.')
            if self._row(tab, inventory_id):
                raise ValueError('The Sheet ID already exists.')
            if latest['sheet'].get('headers') != tab[0]:
                raise ValueError('Sheet headers changed. Review before restoring.')
            pos, row = latest['sheet']['position'], latest['sheet']['row']
            info = {'row': row, 'position': min(pos, len(tab)), 'headers': tab[0]}
            if self.scope == 'business':
                # Saved formulas refer to their own row number: restore only there.
                if pos > len(tab) or not latest['sheet'].get('formulas'):
                    raise ValueError('The Sheet lost rows since this delete. Restore needs review.')
                info['formulas'] = latest['sheet']['formulas']
            pos = info['position']
            return snap, tab, tab[:pos] + [row] + tab[pos:], info
        if operation == 'retry':
            if not latest or snap != latest['after'] or snap['unit']['sheet_pending_fields'] not in ('__delete__', '__restore__'):
                raise ValueError('No unchanged pending lifecycle mirror is available.')
            sheet = latest['sheet']
            if _hash(tab) == sheet['after_hash']:
                intended = tab
            elif _hash(tab) == sheet['before_hash']:
                pos, row = sheet['position'], sheet['row']
                intended = tab[:pos] + tab[pos+1:] if latest['operation'] == 'delete' else tab[:pos] + [row] + tab[pos:]
                if _hash(intended) != sheet['after_hash']:
                    raise ValueError('Sheet changed; reconcile first.')
            else:
                raise ValueError('Sheet changed; reconcile first.')
            return snap, tab, intended, sheet
        raise ValueError('Choose delete, restore or retry.')

    def review(self, *, owner, inventory_id, operation, listing_proof=None):
        owner, inventory_id = _owner(owner), _id(inventory_id)
        with self.engine.connect() as connection:
            snap, tab, intended, info = self._plan(connection, inventory_id, operation)
            table = IsolatedInventoryEdits._inventory(connection)
        if operation in ('delete', 'restore'):
            self._proof(owner, inventory_id, snap['unit']['stockx_listing_id'], listing_proof)
        payload = {'owner': owner, 'inventory_id': inventory_id, 'operation': operation,
                   'snapshot': _hash(snap), 'table': _hash(table), 'tab': _hash(tab), 'intended': _hash(intended)}
        return {'scope': self.scope, 'inventory_id': inventory_id, 'operation': operation,
                'unit': {'inventory_id': inventory_id, **_public_unit(snap['unit']), 'status': snap['unit']['status']},
                'sheet_action': {'delete': 'remove_row', 'restore': 'restore_row', 'retry': 'verify_or_retry'}[operation],
                'review_token': self._signer.dumps(payload), 'expires_in_seconds': REVIEW_SECONDS, 'warnings': []}

    def _result(self, saved):
        with self.engine.connect() as connection:
            unit = connection.execute(select(inventory_units).where(inventory_units.c.inventory_id == saved['inventory_id'])).mappings().one()
        pending = unit['sheet_pending_fields'] in ('__delete__', '__restore__')
        return {'scope': self.scope, 'inventory_id': saved['inventory_id'], 'operation': saved['operation'],
                'request_id': saved['request_id'], 'mirror_state': 'pending' if pending else 'synced', 'status': unit['status']}

    def get_by_request_id(self, *, owner, request_id):
        owner, request_id = _owner(owner), _uuid4(request_id)
        with self.engine.connect() as connection:
            saved = self._saved(connection, request_id)
        return self._result(saved) if saved and saved['owner'] == owner else None

    def _mirror(self, saved, before, after):
        try:
            extra = ({'inserted_formulas': saved['sheet'].get('formulas')}
                     if self.scope == 'business' else {})
            self.sheet.replace_reviewed(before, after, **extra)
            if self.sheet.get_all_values() != after:
                return
        except Exception:
            # A lost reply is recovered by a separately reviewed retry.
            return
        try:
            with self.engine.begin() as connection:
                if self.scope in SHARED_SCOPES:
                    begin_workflow_write(connection)
                current = IsolatedInventoryEdits._snapshot(connection, saved['inventory_id'])
                if current != saved['after']:
                    return
                table = IsolatedInventoryEdits._inventory(connection)
                positions = self._row(after, saved['inventory_id'])
                values = dict(sheet_pending_fields=None, sheet_sync_status='synced',
                              sheet_sync_error=None, sheet_synced_at=utc_now(),
                              sheet_row=positions[0] + 1 if len(positions) == 1 else None)
                connection.execute(update(inventory_units).where(
                    inventory_units.c.inventory_id == saved['inventory_id']).values(**values))
                synced = IsolatedInventoryEdits._snapshot(connection, saved['inventory_id'])
                expected = dict(current['unit'])
                expected.update(values)
                if synced['unit'] != expected or synced['linked'] != current['linked']:
                    raise ValueError('Unexpected sync change.')
                check = IsolatedInventoryEdits._verify_inventory(table,
                    IsolatedInventoryEdits._inventory(connection), saved['inventory_id'], expected)
                IsolatedInventoryEdits._audit(connection, saved['inventory_id'], current['unit'], synced['unit'],
                                               'app_inventory_lifecycle_sync')
                record_activity(connection, event_key=f"inventory-lifecycle-sync:{saved['request_id']}",
                    kind='inventory.lifecycle_journal', status='completed', severity='info',
                    title='Inventory mirror verified',
                    summary=f"Sheet sync verified: {saved['inventory_id']}.",
                    detail=json.dumps({'inventory_id': saved['inventory_id'], 'operation': 'sync',
                                       'request_id': saved['request_id'], 'inventory_check': check}, sort_keys=True),
                    action_url=f"/stock/{saved['inventory_id']}")
        except Exception:
            # The DB remains pending if verification or its audit fails.
            return

    def confirm(self, *, owner, inventory_id, operation, request_id, review_token):
        owner, inventory_id, request_id = _owner(owner), _id(inventory_id), _uuid4(request_id)
        with self._lock, self.sheet._lock, self.engine.connect() as connection:
            begin_workflow_write(connection)
            try:
                prior = self._saved(connection, request_id)
                if prior:
                    if (prior['owner'], prior['inventory_id'], prior['operation']) != (owner, inventory_id, operation):
                        raise ValueError('This request ID belongs to another action.')
                    connection.rollback()
                    return self._result(prior)
                reviewed = self._load(review_token)
                if not isinstance(reviewed, dict) or reviewed.get('snapshot') != _hash(
                        IsolatedInventoryEdits._snapshot(connection, inventory_id)):
                    raise ValueError('The unit changed. Review again.')
                snap, tab, intended, info = self._plan(connection, inventory_id, operation)
                table = IsolatedInventoryEdits._inventory(connection)
                expected = {'owner': owner, 'inventory_id': inventory_id, 'operation': operation,
                            'snapshot': _hash(snap), 'table': _hash(table), 'tab': _hash(tab), 'intended': _hash(intended)}
                if reviewed != expected:
                    raise ValueError('The inventory or Sheet changed. Review again.')
                if operation in ('delete', 'restore') and snap['unit']['stockx_listing_id']:
                    self._listing(inventory_id, snap['unit']['stockx_listing_id'])
                if operation == 'retry':
                    target = self._latest(connection, inventory_id)
                    after = snap
                else:
                    if operation == 'delete':
                        values = {'status': 'Deleted', 'repricer_blocked': True,
                                  'repricer_block_reason': 'inventory_deleted', 'sheet_pending_fields': '__delete__'}
                    else:
                        previous = self._latest(connection, inventory_id)['before']['unit']
                        values = {k: previous[k] for k in ('status', 'repricer_blocked', 'repricer_block_reason')}
                        values['sheet_pending_fields'] = '__restore__'
                    values.update(sheet_sync_status='pending', sheet_sync_error=None, updated_at=utc_now())
                    connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == inventory_id).values(**values))
                    after = IsolatedInventoryEdits._snapshot(connection, inventory_id)
                    expected_unit = dict(snap['unit'])
                    expected_unit.update(values)
                    if after['unit'] != expected_unit or after['linked'] != snap['linked']:
                        raise ValueError('Unexpected lifecycle change; action rolled back.')
                    IsolatedInventoryEdits._verify_inventory(table, IsolatedInventoryEdits._inventory(connection), inventory_id, expected_unit)
                    IsolatedInventoryEdits._audit(connection, inventory_id, snap['unit'], after['unit'], 'app_inventory_lifecycle')
                    target = None
                saved = {'owner': owner, 'request_id': request_id, 'operation': operation, 'inventory_id': inventory_id,
                         'before': snap, 'after': after, 'sheet': {**info, 'before_hash': _hash(tab), 'after_hash': _hash(intended)}}
                detail = json.dumps(saved, sort_keys=True)
                record_activity(connection, event_key=f'inventory-lifecycle:{request_id}', kind='inventory.lifecycle_journal',
                    status='completed', severity='info', title='Inventory lifecycle',
                    summary=f'Inventory {operation}: {inventory_id}.', detail=detail, action_url=f'/stock/{inventory_id}')
                record_activity(connection, event_key=f'inventory-lifecycle-public:{request_id}', kind='inventory.lifecycle',
                    status='completed', severity='info', title='Inventory lifecycle',
                    summary=f'Inventory {operation}: {inventory_id}.', action_url=f'/stock/{inventory_id}')
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            self._mirror(target or saved, tab, intended)
            return self._result(saved)



def validate_lifecycle_copy(connection, inventory_id, rows):
    """Validate lifecycle-owned states before preview reconstructs its copy."""
    inventory_id = _id(inventory_id)
    latest = IsolatedInventoryLifecycle._latest(connection, inventory_id)
    if not latest:
        return False
    current = IsolatedInventoryEdits._snapshot(connection, inventory_id)
    unit = current['unit']
    if unit['sheet_pending_fields'] in ('__delete__', '__restore__'):
        if current != latest['after'] or _hash(rows) not in (latest['sheet']['before_hash'], latest['sheet']['after_hash']):
            raise ValueError('Pending lifecycle state or Sheet changed.')
        return True
    if unit['status'] == 'Deleted':
        if (latest['operation'] != 'delete' or unit['sheet_sync_status'] != 'synced'
                or unit['sheet_pending_fields'] or current['linked'] != latest['after']['linked']
                or any(unit[k] != v for k, v in latest['after']['unit'].items() if k not in SYNC_FIELDS)
                or IsolatedInventoryLifecycle._row(rows, inventory_id)):
            raise ValueError('Deleted lifecycle state or Sheet changed.')
        return True
    return False
