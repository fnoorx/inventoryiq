"""Owner-reviewed reconciliation of one unit against the local copied workbook.

This controller is intentionally restricted to the local PostgreSQL rehearsal.
The Sheet side is a file, and its durable intent precedes any file replacement.
"""
from datetime import datetime, timezone
from dataclasses import replace
from decimal import Decimal, InvalidOperation
import json
import os
import secrets

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import insert, select, update

from mobile_app.direct_sales import _hash, _owner, _uuid4
from mobile_app.inventory_edits import IsolatedInventoryEdits
from mobile_app.isolated_receiving import _id
from mobile_app.workflow_storage import begin_workflow_write, validate_copied_workflow_sheet, validate_workflow_storage
from services.activity_events import record_activity
from services.database_tables import activity_events, inventory_audit, inventory_units
from services.inventory_reconcile import compute_reconcile
from services.inventory_repository import _unit_from_row, join_fields, split_fields, to_storage
from services.inventory_service import parse_sheet_date, parse_sheet_money
from services.sheets import SHEET_FIELD_HEADERS, resolve_sheet_columns, sheet_write_text

FIELDS = ('location', 'purchase_date', 'item_type', 'style_code', 'product_name', 'size',
          'price_paid', 'total_cost', 'status', 'sale_date', 'platform', 'payout',
          'floor_override', 'order_number', 'stockx_listing_id')
MONEY = frozenset(('price_paid', 'total_cost', 'payout', 'floor_override'))
DATES = frozenset(('purchase_date', 'sale_date'))
LIFECYCLE = frozenset(('status', 'sale_date', 'platform', 'payout', 'order_number'))


def _equal(field, shown, value):
    try:
        if field in MONEY:
            parsed = parse_sheet_money(shown)
            return parsed == (None if value is None or value == '' else Decimal(str(value)))
        if field in DATES:
            if not shown.strip() and not value:
                return True
            a, b = parse_sheet_date(shown), parse_sheet_date(value)
            return a is not None and b is not None and a == b
        return sheet_write_text(field, shown).strip() == sheet_write_text(field, value).strip()
    except (ValueError, InvalidOperation, TypeError):
        return False


class SyncResolution:
    def __init__(self, *, engine, scope, test_database_path, sheet):
        if scope != 'business_rehearsal':
            raise ValueError('Sync resolution requires the copied-data rehearsal.')
        validate_workflow_storage(engine, scope, test_database_path)
        validate_copied_workflow_sheet(sheet, scope)
        self.engine, self.sheet, self.scope = engine, sheet, scope
        self._signer = URLSafeTimedSerializer(secrets.token_bytes(32), salt='sync-resolution')
        self.snapshots = sheet.workbook.path.parent / 'sync-resolution-snapshots'

    @staticmethod
    def _lock_linked(connection):
        # Inventory writes are locked by begin_workflow_write. Freeze the
        # linked records whose state is part of the review as well.
        connection.exec_driver_sql(
            'LOCK TABLE app_sales, app_sale_items, app_shipments, packing_cartons, '
            'packing_items, label_scans, processed_stockx_orders IN SHARE ROW EXCLUSIVE MODE')

    def _snapshot(self, connection, inventory_id):
        snap = IsolatedInventoryEdits._snapshot(connection, inventory_id)
        snap['sales'] = IsolatedInventoryEdits._sales(connection, inventory_id)
        return {'unit': snap, 'inventory': IsolatedInventoryEdits._inventory(connection),
                'linked_tables': IsolatedInventoryEdits._linked_tables(connection),
                'tab': self.sheet.get_all_values()}

    def _inspect(self, snapshot, inventory_id):
        tab, unit = snapshot['tab'], snapshot['unit']['unit']
        columns = resolve_sheet_columns(tab[0] if tab else [], required=('inventory_id',))
        index = columns['inventory_id'] - 1
        matches = [i for i, row in enumerate(tab[1:], 1)
                   if len(row) > index and row[index].strip().upper() == inventory_id]
        if len(matches) != 1:
            raise ValueError('Sales must have exactly one row with this inventory ID.')
        pos = matches[0]
        units = {r['inventory_id']: _unit_from_row(r) for r in snapshot['inventory']}
        # Explicit owner review can choose either side of ordinary pending
        # fields. Lifecycle markers remain owned by their dedicated workflow.
        pending = set(split_fields(unit['sheet_pending_fields']))
        if pending & {'__delete__', '__restore__'}:
            raise ValueError('Finish the pending delete or restore first.')
        units[inventory_id] = replace(units[inventory_id], sheet_pending_fields=None)
        result, by_id = compute_reconcile(tab, units)
        if any(x.get('inventory_id') == inventory_id for name in ('different_shoe', 'identity_held', 'duplicate_ids')
               for x in getattr(result, name)) or unit['identity_hold']:
            raise ValueError('This ID appears on a different shoe or is on hold. Correct the ID first.')
        if unit['status'] == 'Deleted':
            raise ValueError('Finish the pending delete or restore first.')
        changes = {c.field: c for c in by_id.get(inventory_id, [])}
        derived = set(changes) - set(FIELDS)
        row = tab[pos]
        fields = []
        for field in FIELDS:
            if field not in columns:
                continue
            col = columns[field] - 1
            shown = row[col] if col < len(row) else ''
            value = unit[field]
            allowed = field in changes and not derived
            reason = None if allowed else 'The existing reconcile rules cannot safely copy this value into the app.'
            fields.append({'field': field, 'label': SHEET_FIELD_HEADERS[field],
                           'app_value': None if value is None else str(value), 'sheet_value': shown,
                           'different': not _equal(field, shown, value), 'pending': field in pending,
                           'sheet_allowed': allowed, 'reason': reason})
        return pos, columns, fields, changes

    def inspect(self, *, owner, inventory_id):
        _owner(owner)
        inventory_id = _id(inventory_id)
        with self.sheet._lock, self.engine.connect() as connection:
            snapshot = self._snapshot(connection, inventory_id)
            _, _, fields, _ = self._inspect(snapshot, inventory_id)
        unit = snapshot['unit']['unit']
        product = {field: unit[field] for field in ('inventory_id', 'product_name', 'size', 'style_code')}
        return {'scope': self.scope, 'inventory_id': inventory_id, 'product': product, 'fields': fields}

    def _plan(self, snapshot, inventory_id, choices):
        if (not isinstance(choices, dict) or not choices or not set(choices) <= set(FIELDS)
                or any(not isinstance(v, str) or v not in ('app', 'sheet') for v in choices.values())):
            raise ValueError('Choose the app or Sheet for each field to resolve.')
        if len(set(choices.values())) != 1:
            raise ValueError('Resolve one source at a time, then review the remaining fields.')
        pos, columns, fields, changes = self._inspect(snapshot, inventory_id)
        entries = {entry['field']: entry for entry in fields}
        if any(f not in entries or not (entries[f]['different'] or entries[f].get('pending')) for f in choices):
            raise ValueError('Choose fields that differ or are pending sync.')
        source = next(iter(choices.values()))
        unit = snapshot['unit']['unit']
        linked = snapshot['unit']['linked']
        if source == 'sheet':
            if any(not entries[f]['sheet_allowed'] and entries[f]['different'] for f in choices):
                raise ValueError('A chosen Sheet value is not supported by the existing reconcile rules.')
            for field in set(choices) & MONEY & set(changes):
                raw = parse_sheet_money(entries[field]['sheet_value'])
                if raw is not None and raw != changes[field].new_value:
                    raise ValueError('A Sheet amount has more than two decimal places. Correct it first.')
            if (set(choices) & LIFECYCLE and (any(linked.values()) or snapshot['unit']['sales']
                    or unit['status'] == 'Sold' or changes.get('status') and changes['status'].new_value == 'Sold')):
                raise ValueError('Linked or sold units require a separate lifecycle correction.')
            if set(choices) & {'sale_date', 'platform', 'payout', 'order_number'}:
                raise ValueError('Sale details require a separate lifecycle correction.')
            if unit['stockx_listing_id'] and 'status' in choices:
                raise ValueError('Review the linked listing before changing status.')
            costs = {'price_paid', 'total_cost'}
            if set(choices) & costs:
                differing_costs = {f for f in costs if f in entries and entries[f]['different']}
                if not differing_costs <= set(choices):
                    raise ValueError('Review both differing purchase cost fields together.')
        intended = [r[:] for r in snapshot['tab']]
        if source == 'app':
            for field in choices:
                col = columns[field] - 1
                while len(intended[pos]) <= col:
                    intended[pos].append('')
                intended[pos][col] = sheet_write_text(field, unit[field])
        return source, [entries[f] for f in choices], changes, intended

    def review(self, *, owner, inventory_id, choices):
        owner, inventory_id = _owner(owner), _id(inventory_id)
        with self.sheet._lock, self.engine.connect() as connection:
            snapshot = self._snapshot(connection, inventory_id)
            source, entries, _, intended = self._plan(snapshot, inventory_id, choices)
        requires_ack = bool(source == 'sheet' and snapshot['unit']['unit']['stockx_listing_id']
                            and set(choices) & {'price_paid', 'total_cost', 'floor_override'})
        token = self._signer.dumps({'owner': owner, 'inventory_id': inventory_id, 'choices': choices,
                                    'snapshot': _hash(snapshot), 'intended': _hash(intended)})
        return {'scope': self.scope, 'inventory_id': inventory_id, 'source': source, 'fields': entries,
                'review_token': token, 'expires_in_seconds': 600,
                'requires_listing_acknowledgement': requires_ack,
                'warnings': ['Cost changes the repricer floor; the existing ask is unchanged and must be reviewed.']
                if requires_ack else []}

    def _saved(self, connection, request_id):
        event = connection.execute(select(activity_events).where(
            activity_events.c.event_key == 'sync-resolution:' + request_id)).mappings().first()
        return json.loads(event['detail']) if event else None

    @staticmethod
    def _pending_values(unit, choices, stamp):
        pending = set(split_fields(unit['sheet_pending_fields']))
        if not pending.intersection(choices):
            return {}
        remaining = pending - set(choices)
        result = {'sheet_pending_fields': join_fields(remaining),
                  'sheet_sync_status': 'pending' if remaining else 'synced'}
        if not remaining:
            result.update(sheet_sync_error=None, sheet_synced_at=stamp)
        return result

    @staticmethod
    def _public_activity(connection, request_id, unit):
        summary = f"{unit['product_name']} · size {unit['size']} · {unit['inventory_id']}"
        record_activity(connection, event_key='sync-resolution-result:' + request_id,
            kind='inventory.sync_resolution_result', status='completed', severity='info',
            title='Sheet values resolved', summary=summary[:500],
            action_url='/operations?resolve=' + unit['inventory_id'])

    def status(self, *, owner, request_id):
        owner, request_id = _owner(owner), _uuid4(request_id)
        with self.engine.connect() as connection:
            data = self._saved(connection, request_id)
        if not data or data['owner'] != owner:
            return None
        return {'scope': self.scope, 'request_id': request_id, 'inventory_id': data['inventory_id'],
                'status': data['status']}

    def confirm(self, *, owner, request_id, review_token, acknowledge_listing_risk=False):
        owner, request_id = _owner(owner), _uuid4(request_id)
        with self.engine.connect() as connection:
            prior = self._saved(connection, request_id)
        if prior:
            if prior['owner'] != owner or prior.get('token_hash') != _hash(review_token):
                raise ValueError('Request ID belongs to another review.')
            if prior['status'] == 'started' and prior['source'] == 'app':
                with (self.snapshots / (request_id + '.json')).open(encoding='utf-8') as stream:
                    journal = json.load(stream)
                return self._finish_app(owner, request_id, journal['before'], journal['intended_tab'])
            return {'scope': self.scope, 'request_id': request_id, 'inventory_id': prior['inventory_id'],
                    'status': prior['status']}
        with self.sheet._lock, self.engine.begin() as connection:
            begin_workflow_write(connection)
            self._lock_linked(connection)
            saved = self._saved(connection, request_id)
            if saved:
                if saved['owner'] != owner or saved.get('token_hash') != _hash(review_token):
                    raise ValueError('Request ID belongs to another review.')
                return {'scope': self.scope, 'request_id': request_id, 'inventory_id': saved['inventory_id'],
                        'status': saved['status']}
            try:
                if not isinstance(review_token, str) or len(review_token) > 10000:
                    raise BadSignature('invalid')
                payload = self._signer.loads(review_token, max_age=600)
            except BadSignature:
                raise ValueError('Review this comparison again.') from None
            if payload.get('owner') != owner:
                raise ValueError('Review this comparison again.')
            inventory_id = _id(payload.get('inventory_id'))
            before = self._snapshot(connection, inventory_id)
            if _hash(before) != payload.get('snapshot'):
                raise ValueError('Inventory, linked records or Sales changed. Review again.')
            source, entries, changes, intended = self._plan(before, inventory_id, payload.get('choices'))
            requires_ack = bool(source == 'sheet' and before['unit']['unit']['stockx_listing_id']
                                and set(payload['choices']) & {'price_paid', 'total_cost', 'floor_override'})
            if requires_ack and acknowledge_listing_risk is not True:
                raise ValueError('Acknowledge that the existing listing ask is unchanged before confirming.')
            if _hash(intended) != payload.get('intended'):
                raise ValueError('Sales changed. Review again.')
            stamp = datetime.now(timezone.utc).isoformat()
            self.snapshots.mkdir(exist_ok=True)
            path = self.snapshots / (request_id + '.json')
            with path.open('x', encoding='utf-8') as output:
                json.dump({'before': before, 'intended_tab': intended}, output, ensure_ascii=False, default=str)
                output.flush()
                os.fsync(output.fileno())
            if source == 'sheet':
                old = before['unit']['unit']
                values = {field: to_storage(field, changes[field].new_value) for field in payload['choices'] if field in changes}
                values.update(self._pending_values(old, payload['choices'], stamp))
                values['updated_at'] = stamp
                connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == inventory_id).values(**values))
                after = self._snapshot(connection, inventory_id)
                expected = dict(old)
                expected.update(values)
                # Compare in the same serialized form used by the snapshot helpers.
                expected = json.loads(json.dumps(expected, default=str))
                IsolatedInventoryEdits._verify_inventory(before['inventory'], after['inventory'], inventory_id, expected)
                if after['unit']['linked'] != before['unit']['linked'] or after['linked_tables'] != before['linked_tables'] or after['tab'] != before['tab']:
                    raise ValueError('Linked records or Sheet changed unexpectedly. Review again.')
                _, _, checked, _ = self._inspect(after, inventory_id)
                remaining = {entry['field']: entry for entry in checked}
                if any(remaining[field]['different'] for field in payload['choices']):
                    raise ValueError('The chosen fields still differ; rolled back.')
                with (self.snapshots / (request_id + '.after.json')).open('x', encoding='utf-8') as output:
                    json.dump(after, output, ensure_ascii=False, default=str)
                    output.flush()
                    os.fsync(output.fileno())
                IsolatedInventoryEdits._audit(connection, inventory_id, old, after['unit']['unit'], 'sheet')
                status = 'completed'
            else:
                # Commit the durable intent before touching the copied workbook.
                status = 'started'
            saved = {'owner': owner, 'inventory_id': inventory_id, 'status': status,
                     'source': source, 'snapshot': request_id, 'choices': payload['choices'],
                     'token_hash': _hash(review_token), 'stamp': stamp}
            record_activity(connection, event_key='sync-resolution:' + request_id, kind='inventory.sync_resolution_journal',
                status=status, severity='info', title='Copied sync resolution',
                summary=f'{inventory_id}: {source} values reviewed.', detail=json.dumps(saved), action_url='/operations?resolve=' + inventory_id)
            if source == 'sheet':
                self._public_activity(connection, request_id, after['unit']['unit'])
        if source == 'app':
            return self._finish_app(owner, request_id, before, intended)
        return {'scope': self.scope, 'request_id': request_id, 'inventory_id': inventory_id, 'status': status}

    def _finish_app(self, owner, request_id, before, intended):
        with self.sheet._lock, self.engine.begin() as connection:
            begin_workflow_write(connection)
            self._lock_linked(connection)
            saved = self._saved(connection, request_id)
            if not saved or saved['owner'] != owner or saved['source'] != 'app':
                raise ValueError('Saved request is unavailable.')
            if saved['status'] == 'completed':
                return {'scope': self.scope, 'request_id': request_id, 'inventory_id': saved['inventory_id'], 'status': 'completed'}
            current = self._snapshot(connection, saved['inventory_id'])
            current_without_tab = dict(current)
            current_without_tab['tab'] = before['tab']
            if _hash(current_without_tab) != _hash(before) or current['tab'] not in (before['tab'], intended):
                raise ValueError('Inventory or Sales changed. Review this request.')
            if current['tab'] == before['tab']:
                self.sheet.replace_reviewed(before['tab'], intended)
            after = self._snapshot(connection, saved['inventory_id'])
            expected = dict(before)
            expected['tab'] = intended
            if after != expected:
                raise ValueError('Inventory or Sales changed unexpectedly. Review this request.')
            _, _, before_fields, _ = self._inspect(before, saved['inventory_id'])
            _, _, after_fields, _ = self._inspect(after, saved['inventory_id'])
            before_by_field = {entry['field']: entry for entry in before_fields}
            after_by_field = {entry['field']: entry for entry in after_fields}
            if any(after_by_field[field]['different'] for field in saved['choices']):
                raise ValueError('Sales did not retain the reviewed values. Review this request.')
            after_path = self.snapshots / (request_id + '.after.json')
            if after_path.exists():
                with after_path.open(encoding='utf-8') as stream:
                    if _hash(json.load(stream)) != _hash(after):
                        raise ValueError('Saved result differs. Review this request.')
            else:
                with after_path.open('x', encoding='utf-8') as output:
                    json.dump(after, output, ensure_ascii=False, default=str)
                    output.flush()
                    os.fsync(output.fileno())
            from uuid import uuid4
            stamp = saved['stamp']
            connection.execute(insert(inventory_audit), [{
                'audit_id': uuid4().hex, 'inventory_id': saved['inventory_id'], 'field': field,
                'old_value': before_by_field[field]['sheet_value'],
                'new_value': after_by_field[field]['sheet_value'], 'source': 'app_copied_sheet_resolution',
                'changed_at': stamp} for field in saved['choices']])
            old_unit = after['unit']['unit']
            pending_values = self._pending_values(old_unit, saved['choices'], stamp)
            final = after
            if pending_values:
                pending_values['updated_at'] = stamp
                connection.execute(update(inventory_units).where(
                    inventory_units.c.inventory_id == saved['inventory_id']).values(**pending_values))
                final = self._snapshot(connection, saved['inventory_id'])
                expected_unit = dict(old_unit)
                expected_unit.update(pending_values)
                IsolatedInventoryEdits._verify_inventory(after['inventory'], final['inventory'],
                                                          saved['inventory_id'], expected_unit)
                if (final['unit']['linked'] != after['unit']['linked'] or final['unit']['sales'] != after['unit']['sales']
                        or final['linked_tables'] != after['linked_tables'] or final['tab'] != after['tab']):
                    raise ValueError('Linked records or Sheet changed unexpectedly. Review this request.')
                IsolatedInventoryEdits._audit(connection, saved['inventory_id'], old_unit, final['unit']['unit'],
                                               'app_copied_sheet_resolution')
            final_path = self.snapshots / (request_id + '.final.json')
            if final_path.exists():
                with final_path.open(encoding='utf-8') as stream:
                    if _hash(json.load(stream)) != _hash(final):
                        raise ValueError('Saved result differs. Review this request.')
            else:
                with final_path.open('x', encoding='utf-8') as output:
                    json.dump(final, output, ensure_ascii=False, default=str)
                    output.flush()
                    os.fsync(output.fileno())
            saved['status'] = 'completed'
            connection.execute(update(activity_events).where(activity_events.c.event_key == 'sync-resolution:' + request_id).values(
                status='completed', detail=json.dumps(saved)))
            self._public_activity(connection, request_id, old_unit)
        return {'scope': self.scope, 'request_id': request_id, 'inventory_id': saved['inventory_id'], 'status': 'completed'}
