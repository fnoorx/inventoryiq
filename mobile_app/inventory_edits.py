"""Reviewed inventory edits and corrections, restricted to an explicitly bound test SQLite file.

One permanent inventory ID per review. Status changes, sale corrections and
cost/floor corrections share the same signed review -> confirm -> undo flow.
Linked app sales are updated in the same transaction only where their fields
are true copies of the unit; the provider (StockX) order or listing is never
touched.
"""
from datetime import date
from decimal import Decimal, InvalidOperation
import json
import secrets
import threading
from types import SimpleNamespace
from uuid import uuid4

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import select, update

from mobile_app.direct_sales import _owner, _uuid4, _hash
from mobile_app.isolated_receiving import _id
from mobile_app.workflow_storage import begin_workflow_write, validate_workflow_storage
from services.activity_events import record_activity
from services.database_tables import (activity_events, inventory_units, inventory_audit,
    packing_items, packing_cartons, app_sales, app_sale_items, app_shipments, label_scans,
    processed_stockx_orders, repricer_decisions, repricer_runs)
from services.inventory_reconcile import APP_ASK_BLOCK_REASONS
from services.inventory_repository import utc_now
from services.repricer_fees import floor_for, min_ask

UNIT_FIELDS = frozenset({'location', 'purchase_date', 'item_type', 'style_code', 'product_name',
                         'size', 'price_paid', 'total_cost', 'floor_override', 'receipt_reference'})
SALE_FIELDS = ('sale_date', 'payout', 'platform', 'order_number')
FIELDS = frozenset(UNIT_FIELDS | {'status', *SALE_FIELDS})
IDENTITY = frozenset({'item_type', 'style_code', 'product_name', 'size'})
MONEY = frozenset({'price_paid', 'total_cost', 'floor_override', 'payout'})
SHEET_FIELDS = FIELDS
SYNC_FIELDS = frozenset({'sheet_sync_status', 'sheet_pending_fields', 'sheet_sync_error',
                         'sheet_row', 'sheet_synced_at', 'updated_at'})
REVIEW_SECONDS = 600
CENT = Decimal('.01')

# Coordinator-chosen status defaults (2026-11-16); change them here.
SOLD = 'Sold'
FREE_STATUSES = ('Pending', 'Inventory', 'Consigned', 'On Hold', 'Personal')
STATUSES = (*FREE_STATUSES, SOLD)
# A packed unit must stay available for its carton.
CARTON_BLOCKED_STATUSES = frozenset({'Personal', SOLD})
ASK_BELOW_FLOOR, ASK_UNVERIFIED = APP_ASK_BLOCK_REASONS
# Saved repricer live states whose resulting ask is not known.
UNCERTAIN_LIVE = frozenset({'submitted', 'uncertain', 'prepared'})
LINKED_TABLES = (app_sales, app_sale_items, app_shipments, packing_cartons, packing_items,
                 label_scans, processed_stockx_orders)


def _plain(value):
    return json.loads(json.dumps(value, default=str, sort_keys=True))


def _money(value):
    return None if value is None or value == '' else Decimal(str(value)).quantize(CENT)


def _norm(field, value):
    return _money(value) if field in MONEY else value


def _profit(unit):
    """Payout minus total cost, or None when either is missing (never 0)."""
    payout, cost = _money(unit['payout']), _money(unit['total_cost'])
    return None if payout is None or cost is None else format(payout - cost, '.2f')


def _public_unit(unit):
    values = {key: unit[key] for key in sorted(FIELDS)}
    for field in MONEY:
        if values[field] is not None:
            values[field] = str(Decimal(str(values[field])).quantize(CENT))
    return values


def _public(data):
    hidden = ('owner', 'before', 'after', 'sales_before', 'sales_after')
    result = {key: value for key, value in data.items() if key not in hidden}
    result['before'] = _public_unit(data['before']['unit'])
    result['after'] = _public_unit(data['after']['unit'])
    return result


def _changes(value):
    if not isinstance(value, dict) or not value or not set(value) <= FIELDS:
        raise ValueError('Choose supported inventory fields to edit.')
    result = {}
    for field, item in value.items():
        if field in MONEY:
            if field == 'floor_override' and item in (None, ''):
                result[field] = None
                continue
            if not isinstance(item, str) or len(item) > 20:
                raise ValueError('Enter a positive amount with at most two decimal places.')
            try:
                amount = Decimal(item)
                if not amount.is_finite() or amount <= 0 or amount > Decimal('9999999999.99') or amount != amount.quantize(CENT):
                    raise ValueError
            except (InvalidOperation, ValueError):
                raise ValueError('Enter a positive amount with at most two decimal places.') from None
            result[field] = str(amount.quantize(CENT))
            continue
        if not isinstance(item, str) or len(item) > 200 or any(ord(c) < 32 for c in item):
            raise ValueError('Enter valid inventory text (up to 200 characters).')
        item = item.strip()
        if field == 'status':
            if item == 'Deleted':
                raise ValueError('Use Delete to remove this unit.')
            if item not in STATUSES:
                raise ValueError('Choose a supported status.')
        elif field == 'order_number':
            result[field] = item or None
            continue
        elif not item and field != 'receipt_reference':
            raise ValueError('Required inventory fields cannot be blank.')
        if field in ('purchase_date', 'sale_date'):
            try:
                item = date.fromisoformat(item).strftime('%m/%d/%Y')
            except ValueError:
                raise ValueError(f"Use an ISO {field.replace('_', ' ')}.") from None
        result[field] = item
    return result


def _flag_reason(unit, flag):
    existing = unit['repricer_block_reason'] if unit['repricer_blocked'] else None
    return flag if not existing or flag in existing else f'{existing}; {flag}'


class IsolatedInventoryEdits:
    def __init__(self, *, engine, scope, test_database_path):
        validate_workflow_storage(engine, scope, test_database_path)
        self.engine = engine
        self.scope = scope
        self._signer = URLSafeTimedSerializer(secrets.token_bytes(32), salt='isolated-inventory-edits')
        self._lock = threading.RLock()

    @staticmethod
    def _snapshot(connection, inventory_id):
        unit = connection.execute(select(inventory_units).where(inventory_units.c.inventory_id == inventory_id)).mappings().one_or_none()
        if unit is None:
            raise ValueError('Inventory ID was not found.')
        linked = {}
        for table, column in ((packing_items, packing_items.c.inventory_id),
                              (app_sale_items, app_sale_items.c.inventory_id),
                              (app_shipments, app_shipments.c.inventory_id),
                              (label_scans, label_scans.c.linked_inventory_id)):
            rows = connection.execute(select(table).where(column == inventory_id)).mappings().all()
            linked[table.name] = sorted((_plain(dict(row)) for row in rows), key=lambda x: json.dumps(x, sort_keys=True))
        return {'unit': _plain(dict(unit)), 'linked': linked}

    @staticmethod
    def _sales(connection, inventory_id):
        rows = connection.execute(select(app_sales).join(
            app_sale_items, app_sale_items.c.sale_id == app_sales.c.sale_id).where(
            app_sale_items.c.inventory_id == inventory_id).order_by(app_sales.c.sale_id)).mappings().all()
        return [_plain(dict(row)) for row in rows]

    @staticmethod
    def _inventory(connection):
        return [_plain(dict(row)) for row in connection.execute(
            select(inventory_units).order_by(inventory_units.c.inventory_id)).mappings()]

    @staticmethod
    def _linked_tables(connection):
        return {table.name: sorted((_plain(dict(row)) for row in connection.execute(select(table)).mappings()),
                                   key=lambda x: json.dumps(x, sort_keys=True)) for table in LINKED_TABLES}

    @staticmethod
    def _verify_inventory(before, after, inventory_id, expected_unit):
        intended = [expected_unit if row['inventory_id'] == inventory_id else row for row in before]
        if intended != after:
            raise ValueError('Unexpected inventory change; action rolled back.')
        return {'before_digest': _hash(before), 'after_digest': _hash(after), 'count': len(before)}

    @staticmethod
    def _item_updates(sale_updates, stamp):
        """Cancelling a sale releases its unit; undoing that claims it again."""
        updates = {}
        for sale_id, fields in sale_updates.items():
            if fields.get('state') == 'cancelled':
                updates[sale_id] = {'released_at': stamp}
            elif fields.get('state') == 'sold':
                updates[sale_id] = {'released_at': None}
        return updates

    @staticmethod
    def _apply_item_updates(connection, linked, item_updates):
        current = {row['sale_id']: row for row in linked['app_sale_items']}
        for sale_id, fields in item_updates.items():
            if sale_id not in current:
                raise ValueError('Linked app sale changed; action rolled back.')
            old = current[sale_id]['released_at']
            if (old is None) == (fields['released_at'] is None):
                raise ValueError('Linked app sale changed; action rolled back.')
            # Expected-old-value check: only the reviewed release state changes.
            matches = (app_sale_items.c.released_at.is_(None) if old is None
                       else app_sale_items.c.released_at == old)
            changed = connection.execute(update(app_sale_items).where(
                app_sale_items.c.sale_id == sale_id, matches).values(**fields))
            if changed.rowcount != 1:
                raise ValueError('Linked app sale changed; action rolled back.')

    @staticmethod
    def _with_item_updates(linked, item_updates):
        expected = json.loads(json.dumps(linked))
        for row in expected['app_sale_items']:
            row.update(item_updates.get(row['sale_id'], {}))
        expected['app_sale_items'].sort(key=lambda x: json.dumps(x, sort_keys=True))
        return expected

    @staticmethod
    def _verify_linked(before, after, sale_updates, processed_add=None, item_updates=None):
        intended = json.loads(json.dumps(before))
        for row in intended['app_sales']:
            row.update(sale_updates.get(row['sale_id'], {}))
        for row in intended['app_sale_items']:
            row.update((item_updates or {}).get(row['sale_id'], {}))
        if processed_add:
            intended['processed_stockx_orders'].append({'order_number': processed_add})
        intended = {name: sorted(rows, key=lambda x: json.dumps(x, sort_keys=True)) for name, rows in intended.items()}
        if intended != after:
            raise ValueError('Unexpected linked record change; action rolled back.')
        return {'before_digest': _hash(before), 'after_digest': _hash(after)}

    @staticmethod
    def _current_ask(connection, listing_id):
        """Latest saved repricer view of the listing's ask; None when unknown."""
        row = connection.execute(select(
            repricer_decisions.c.current_ask, repricer_decisions.c.inventory_type,
            repricer_decisions.c.proposed, repricer_decisions.c.live_status).join(
            repricer_runs, repricer_runs.c.run_id == repricer_decisions.c.run_id).where(
            repricer_decisions.c.listing_id == listing_id).order_by(
            repricer_runs.c.started_at.desc(), repricer_decisions.c.decision_id.desc()).limit(1)).mappings().first()
        if row is None or row['live_status'] in UNCERTAIN_LIVE:
            return None, None
        ask = row['proposed'] if row['live_status'] == 'confirmed' and row['proposed'] is not None else row['current_ask']
        return _money(ask), row['inventory_type']

    @classmethod
    def _ask_check(cls, connection, before_unit, after_unit):
        """Return (short reason, flag) when a raised floor may exceed the linked ask."""
        listing = before_unit['stockx_listing_id']
        if not listing or after_unit['status'] == SOLD:
            # A sold unit's listing has no live ask left to protect.
            return None, None
        def basis(unit):
            return SimpleNamespace(repricer_blocked=False, repricer_block_reason=None,
                                   floor_override=_money(unit['floor_override']),
                                   total_cost=_money(unit['total_cost']))
        old, new = floor_for(basis(before_unit)).amount, floor_for(basis(after_unit)).amount
        if new is None or (old is not None and new <= old):
            return None, None
        ask, kind = cls._current_ask(connection, listing)
        needed = min_ask(basis(after_unit), kind).ask
        if ask is None or needed is None:
            return f'Current ask is unknown; check the listing against the new floor CAD {new:.2f}.', ASK_UNVERIFIED
        if needed > ask:
            return (f'Floor CAD {new:.2f} needs an ask of CAD {needed:.2f}, above the current ask CAD {ask:.2f}.',
                    ASK_BELOW_FLOOR)
        return None, None

    def _plan(self, connection, before, changes):
        unit, linked = before['unit'], before['linked']
        sales = self._sales(connection, unit['inventory_id'])
        if unit['status'] not in STATUSES or unit['identity_hold']:
            raise ValueError('This unit is not eligible for editing.')
        if unit['sheet_pending_fields'] or unit['sheet_sync_status'] != 'synced':
            raise ValueError('Resolve the pending Sheet sync before editing.')
        if (any(sale['state'] not in ('sold', 'cancelled') for sale in sales)
                or sum(sale['state'] == 'sold' for sale in sales) > 1):
            raise ValueError('Linked app sale needs review.')
        sale = next((row for row in sales if row['state'] == 'sold'), None)
        packed = any(row['state'] == 'packed' for row in linked['packing_items'])
        shipped = any(row['state'] != 'failed' for row in linked['app_shipments'])
        was_sold = unit['status'] == SOLD
        target = changes.get('status', unit['status'])
        given = set(changes) & set(SALE_FIELDS)
        if not was_sold and (sale or any(unit[k] for k in ('sale_date', 'platform', 'order_number'))
                             or unit['payout'] is not None):
            raise ValueError('Existing sale records need review.')
        after = dict(unit)
        after.update(changes)
        warnings = []
        if any(field in changes and str(unit[field]) != changes[field] for field in IDENTITY):
            if unit['stockx_listing_id'] or unit['order_number'] or linked['label_scans']:
                raise ValueError('Identity changes on listing, order or scan-linked units need separate review.')
            after.update(stockx_product_id='', stockx_variant_id='')
        if target != unit['status']:
            if was_sold:
                if shipped:
                    raise ValueError('Shipped — record a return first.')
                if given:
                    raise ValueError('Sale details are cleared when a unit leaves Sold.')
                after.update(sale_date=None, payout=None, platform=None, order_number=None)
            elif target == SOLD:
                if not all(changes.get(field) for field in ('sale_date', 'payout', 'platform')):
                    raise ValueError('Sold needs the sale date, payout and platform.')
                if unit['stockx_listing_id']:
                    raise ValueError('Linked StockX listing — record this sale through the listing first.')
                after['order_number'] = changes.get('order_number')
            elif given:
                raise ValueError('Sale details apply only to Sold units.')
            if packed and target in CARTON_BLOCKED_STATUSES:
                raise ValueError('Packed in a carton — remove it from the carton first.')
        elif given:
            if not was_sold:
                raise ValueError('Sale details apply only to Sold units.')
            if 'order_number' in given:
                raise ValueError('Order numbers are not corrected here.')
            if sale and given & {'sale_date', 'platform'}:
                raise ValueError('This app sale keeps its own sale date and platform.')
        sale_updates = {}
        if sale is not None:
            leaving = target != SOLD
            touched = leaving or any(_norm(f, after[f]) != _norm(f, unit[f]) for f in ('payout', 'total_cost'))
            if touched:
                if sale['mirror_state'] == 'awaiting_net':
                    raise ValueError('Complete the app sale net received first.')
                if sale['mirror_state'] != 'synced':
                    raise ValueError("Finish the app sale's Sheet sync first.")
                if (_money(sale['net_received']) != _money(unit['payout'])
                        or _money(sale['profit']) != _money(_profit(unit))):
                    raise ValueError('App sale and unit amounts differ; reconcile first.')
                if leaving:
                    sale_updates[sale['sale_id']] = {'state': 'cancelled'}
                    warnings.append('Its app sale will be marked cancelled; the record is kept.')
                else:
                    new = {'net_received': format(_money(after['payout']), '.2f'), 'profit': _profit(after)}
                    sale_updates[sale['sale_id']] = {k: v for k, v in new.items() if sale[k] != v}
        processed_add = None
        if was_sold and target != SOLD and unit['order_number']:
            known = connection.execute(select(processed_stockx_orders.c.order_number).where(
                processed_stockx_orders.c.order_number == unit['order_number'])).first()
            if known is None:
                # Keep a later order sync from re-importing the undone sale.
                processed_add = unit['order_number']
        if unit['order_number'] and (given or target != unit['status']):
            warnings.append('The StockX order stays unchanged; only business records and the Sheet change.')
        unsafe, flag = self._ask_check(connection, unit, after)
        if flag:
            after.update(repricer_blocked=True, repricer_block_reason=_flag_reason(unit, flag))
        if any(unit[field] and unit[field] != after[field] for field in ('stockx_product_id', 'stockx_variant_id')):
            warnings.insert(0, 'Catalog match will be cleared.')
        changed = sorted(field for field in after if _norm(field, after[field]) != _norm(field, unit[field]))
        if not set(changed) & FIELDS:
            raise ValueError('No inventory values changed.')
        if self.scope == 'business' and 'price_paid' in changed and 'total_cost' not in changed:
            # The live Sheet's Total Cost formula follows Price Paid; the
            # database would keep the old cost. Write both, reviewed.
            raise ValueError('Also update Total cost.')
        return {'after': after, 'changed': changed, 'sales': sales, 'sale_updates': sale_updates,
                'processed_add': processed_add, 'unsafe': unsafe, 'warnings': warnings}

    @staticmethod
    def _token_body(owner, inventory_id, changes, before, plan):
        return {'owner': owner, 'inventory_id': inventory_id, 'changes': changes,
                'snapshot': _hash(before), 'sales': _hash(plan['sales']), 'unsafe': plan['unsafe']}

    def review(self, *, owner, inventory_id, changes):
        owner, inventory_id, changes = _owner(owner), _id(inventory_id), _changes(changes)
        with self.engine.connect() as connection:
            before = self._snapshot(connection, inventory_id)
            plan = self._plan(connection, before, changes)
        after = plan['after']
        token = self._signer.dumps(self._token_body(owner, inventory_id, changes, before, plan))
        flagged = 'repricer_block_reason' in plan['changed'] or 'repricer_blocked' in plan['changed']
        return {'scope': self.scope, 'inventory_id': inventory_id, 'before': _public_unit(before['unit']),
                'after': _public_unit(after), 'review_token': token, 'expires_in_seconds': REVIEW_SECONDS,
                'profit': {'before': _profit(before['unit']), 'after': _profit(after)},
                'unsafe_ask': plan['unsafe'], 'requires_acknowledgement': plan['unsafe'] is not None,
                'repricer_flag': after['repricer_block_reason'] if flagged else None,
                'warnings': plan['warnings']}

    def _load(self, token):
        try:
            if not isinstance(token, str) or len(token) > 6000:
                raise BadSignature('invalid')
            return self._signer.loads(token, max_age=REVIEW_SECONDS)
        except (BadSignature, SignatureExpired):
            raise ValueError('Review this change again.') from None

    @staticmethod
    def _saved(connection, request_id):
        detail = connection.execute(select(activity_events.c.detail).where(
            activity_events.c.event_key == f'inventory-edit:{request_id}')).scalar_one_or_none()
        return json.loads(detail) if detail else None

    def get_by_request_id(self, *, owner, request_id):
        owner, request_id = _owner(owner), _uuid4(request_id)
        with self.engine.connect() as connection:
            saved = self._saved(connection, request_id)
        return {'scope': self.scope, **_public(saved)} if saved and saved['owner'] == owner else None

    @staticmethod
    def _audit(connection, inventory_id, before, after, source):
        now = utc_now()
        for field in before:
            if before[field] != after[field]:
                connection.execute(inventory_audit.insert().values(audit_id=uuid4().hex,
                    inventory_id=inventory_id, field=field, old_value=None if before[field] is None else str(before[field]),
                    new_value=None if after[field] is None else str(after[field]), source=source, changed_at=now))

    @staticmethod
    def _audit_links(connection, inventory_id, sales_before, sales_after, processed_add, source):
        now = utc_now()
        rows = []
        after_by_id = {sale['sale_id']: sale for sale in sales_after}
        for sale in sales_before:
            for key, old in sale.items():
                new = after_by_id.get(sale['sale_id'], {}).get(key)
                if old != new:
                    rows.append((f'app_sale.{key}', old, new))
        if processed_add:
            rows.append(('processed_stockx_order', None, processed_add))
        for field, old, new in rows:
            connection.execute(inventory_audit.insert().values(audit_id=uuid4().hex, inventory_id=inventory_id,
                field=field, old_value=None if old is None else str(old), new_value=None if new is None else str(new),
                source=source, changed_at=now))

    @staticmethod
    def _record(connection, request_id, data, title):
        record_activity(connection, event_key=f'inventory-edit:{request_id}', kind='inventory.edit_journal',
            status='completed', severity='info', title=title,
            summary=f"{title}: {data['inventory_id']}.", detail=json.dumps(data, sort_keys=True),
            action_url=f"/stock/{data['inventory_id']}")
        record_activity(connection, event_key=f'inventory-edit-public:{request_id}', kind='inventory.edited',
            status='completed', severity='warning' if data.get('unsafe_ask') else 'info', title=title,
            summary=f"{title}: {data['inventory_id']}.", action_url=f"/stock/{data['inventory_id']}")

    @staticmethod
    def _check_saved(before_unit, after_unit, values):
        if any(after_unit[field] != before_unit[field] for field in before_unit if field not in values):
            raise ValueError('Unexpected unit change; action rolled back.')
        for field, value in values.items():
            actual = after_unit[field]
            if field in MONEY and value is not None:
                if actual is None or Decimal(str(actual)) != Decimal(str(value)):
                    raise ValueError('Amount did not save correctly.')
            elif actual != value:
                raise ValueError('Value did not save correctly.')

    def confirm(self, *, owner, inventory_id, changes, request_id, review_token, acknowledge_unsafe_ask=False):
        owner, inventory_id, request_id = _owner(owner), _id(inventory_id), _uuid4(request_id)
        changes = _changes(changes)
        if not isinstance(acknowledge_unsafe_ask, bool):
            raise ValueError('Acknowledge the unsafe ask explicitly.')
        with self._lock, self.engine.connect() as connection:
            begin_workflow_write(connection)
            try:
                prior = self._saved(connection, request_id)
                if prior:
                    if (prior['owner'], prior['inventory_id'], prior.get('changes'), prior['operation']) != (owner, inventory_id, changes, 'edit'):
                        raise ValueError('This request ID belongs to another action.')
                    connection.rollback()
                    return {'scope': self.scope, **_public(prior)}
                reviewed = self._load(review_token)
                before = self._snapshot(connection, inventory_id)
                plan = self._plan(connection, before, changes)
                if reviewed != self._token_body(owner, inventory_id, changes, before, plan):
                    raise ValueError('The unit changed. Review it again.')
                if plan['unsafe'] and acknowledge_unsafe_ask is not True:
                    raise ValueError('Confirm saving despite the unsafe ask.')
                table_before = self._inventory(connection)
                linked_before = self._linked_tables(connection)
                values = {field: plan['after'][field] for field in plan['changed']}
                pending = sorted(set(plan['changed']) & SHEET_FIELDS)
                values.update(updated_at=utc_now())
                if pending:
                    values.update(sheet_pending_fields=','.join(pending), sheet_sync_status='pending')
                connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == inventory_id).values(**values))
                for sale_id, fields in plan['sale_updates'].items():
                    if fields:
                        connection.execute(update(app_sales).where(app_sales.c.sale_id == sale_id).values(**fields))
                # Release the cancelled sale's unit in the same transaction.
                item_updates = self._item_updates(plan['sale_updates'], values['updated_at'])
                self._apply_item_updates(connection, before['linked'], item_updates)
                if plan['processed_add']:
                    connection.execute(processed_stockx_orders.insert().values(order_number=plan['processed_add']))
                after = self._snapshot(connection, inventory_id)
                self._check_saved(before['unit'], after['unit'], values)
                if after['linked'] != self._with_item_updates(before['linked'], item_updates):
                    raise ValueError('Unexpected linked record change; action rolled back.')
                table_check = self._verify_inventory(table_before, self._inventory(connection), inventory_id, after['unit'])
                linked_check = self._verify_linked(linked_before, self._linked_tables(connection),
                                                   plan['sale_updates'], plan['processed_add'], item_updates)
                sales_after = self._sales(connection, inventory_id)
                self._audit(connection, inventory_id, before['unit'], after['unit'], 'app_inventory_edit')
                self._audit_links(connection, inventory_id, plan['sales'], sales_after, plan['processed_add'], 'app_inventory_edit')
                data = {'owner': owner, 'request_id': request_id, 'operation': 'edit', 'inventory_id': inventory_id,
                        'changes': changes, 'before': before, 'after': after,
                        'sales_before': plan['sales'], 'sales_after': sales_after,
                        'processed_added': plan['processed_add'],
                        'profit': {'before': _profit(before['unit']), 'after': _profit(after['unit'])},
                        'unsafe_ask': plan['unsafe'], 'acknowledged_unsafe_ask': bool(plan['unsafe']),
                        'inventory_check': table_check, 'linked_check': linked_check,
                        'mirror_state': 'pending' if pending else 'not_needed'}
                self._record(connection, request_id, data, 'Inventory edited')
                connection.commit()
                return {'scope': self.scope, **_public(data)}
            except Exception:
                connection.rollback()
                raise

    @staticmethod
    def _undo_mode(connection, saved, current, sales):
        rows = connection.execute(select(activity_events.c.detail).where(
            activity_events.c.kind.in_(('inventory.edit_journal', 'inventory.lifecycle_journal'))).order_by(activity_events.c.id.desc())).scalars()
        latest = next((json.loads(detail) for detail in rows
                       if json.loads(detail).get('inventory_id') == saved['inventory_id']), None)
        if not latest or latest.get('request_id') != saved['request_id']:
            raise ValueError('A later inventory action prevents undo.')
        if sales != saved.get('sales_after', []):
            raise ValueError('The unit or linked records changed. Undo is unavailable.')
        if current == saved['after']:
            return 'unmirrored'
        previous = saved['after']
        unit = current['unit']
        if (unit['sheet_sync_status'] == 'synced' and not unit['sheet_pending_fields']
                and current['linked'] == previous['linked']
                and all(unit[key] == value for key, value in previous['unit'].items()
                        if key not in SYNC_FIELDS)):
            return 'mirrored'
        raise ValueError('The unit or linked records changed. Undo is unavailable.')

    @staticmethod
    def _undo_values(saved, current, mode):
        old, new = saved['before']['unit'], saved['after']['unit']
        changed = sorted(key for key in old if key not in SYNC_FIELDS and old[key] != new[key])
        if mode == 'unmirrored':
            restored = dict(old)
            restored.pop('inventory_id')
            expected_unit = dict(old)
        else:
            restored = {field: old[field] for field in changed}
            restored.update(sheet_pending_fields=','.join(sorted(set(changed) & SHEET_FIELDS)),
                            sheet_sync_status='pending')
            expected_unit = dict(current['unit'])
            expected_unit.update(restored)
        after_by_id = {sale['sale_id']: sale for sale in saved.get('sales_after', [])}
        sale_updates = {}
        for sale in saved.get('sales_before', []):
            later = after_by_id.get(sale['sale_id'], {})
            fields = {key: value for key, value in sale.items() if later.get(key) != value}
            if fields:
                sale_updates[sale['sale_id']] = fields
        return restored, expected_unit, sale_updates

    def review_undo(self, *, owner, request_id):
        owner, request_id = _owner(owner), _uuid4(request_id)
        with self.engine.connect() as connection:
            saved = self._saved(connection, request_id)
            if not saved or saved['owner'] != owner or saved['operation'] != 'edit':
                raise ValueError('Edit was not found.')
            current = self._snapshot(connection, saved['inventory_id'])
            sales = self._sales(connection, saved['inventory_id'])
            mode = self._undo_mode(connection, saved, current, sales)
            _, expected_unit, _ = self._undo_values(saved, current, mode)
            if self._ask_check(connection, current['unit'], expected_unit)[0]:
                raise ValueError('Undo would raise the floor above a linked ask; use Edit instead.')
        token = self._signer.dumps({'owner': owner, 'request_id': request_id, 'snapshot': _hash(current), 'sales': _hash(sales)})
        return {'scope': self.scope, 'inventory_id': saved['inventory_id'], 'before': _public_unit(current['unit']),
                'after': _public_unit(saved['before']['unit']), 'review_token': token, 'expires_in_seconds': REVIEW_SECONDS,
                'profit': {'before': _profit(current['unit']), 'after': _profit(saved['before']['unit'])}}

    def confirm_undo(self, *, owner, request_id, undo_request_id, review_token):
        owner, request_id, undo_request_id = _owner(owner), _uuid4(request_id), _uuid4(undo_request_id)
        with self._lock, self.engine.connect() as connection:
            begin_workflow_write(connection)
            try:
                prior = self._saved(connection, undo_request_id)
                if prior:
                    if prior['owner'] != owner or prior['operation'] != 'undo' or prior['original_request_id'] != request_id:
                        raise ValueError('This request ID belongs to another action.')
                    connection.rollback()
                    return {'scope': self.scope, **_public(prior)}
                saved = self._saved(connection, request_id)
                if not saved or saved['owner'] != owner or saved['operation'] != 'edit':
                    raise ValueError('Edit was not found.')
                current = self._snapshot(connection, saved['inventory_id'])
                sales = self._sales(connection, saved['inventory_id'])
                mode = self._undo_mode(connection, saved, current, sales)
                if self._load(review_token) != {'owner': owner, 'request_id': request_id,
                                                'snapshot': _hash(current), 'sales': _hash(sales)}:
                    raise ValueError('The unit or linked records changed. Undo is unavailable.')
                restored, expected_unit, sale_updates = self._undo_values(saved, current, mode)
                if self._ask_check(connection, current['unit'], expected_unit)[0]:
                    raise ValueError('Undo would raise the floor above a linked ask; use Edit instead.')
                table_before = self._inventory(connection)
                linked_before = self._linked_tables(connection)
                restored['updated_at'] = utc_now()
                connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == saved['inventory_id']).values(**restored))
                for sale_id, fields in sale_updates.items():
                    connection.execute(update(app_sales).where(app_sales.c.sale_id == sale_id).values(**fields))
                # Restoring a cancelled sale claims its unit again; the partial
                # unique index refuses this if another active sale holds it.
                item_updates = self._item_updates(sale_updates, restored['updated_at'])
                self._apply_item_updates(connection, current['linked'], item_updates)
                after = self._snapshot(connection, saved['inventory_id'])
                expected_unit['updated_at'] = restored['updated_at']
                if (after['unit'] != expected_unit
                        or after['linked'] != self._with_item_updates(current['linked'], item_updates)):
                    raise ValueError('Undo did not restore the reviewed unit.')
                table_check = self._verify_inventory(table_before, self._inventory(connection), saved['inventory_id'], expected_unit)
                linked_check = self._verify_linked(linked_before, self._linked_tables(connection), sale_updates,
                                                   None, item_updates)
                sales_after = self._sales(connection, saved['inventory_id'])
                if sales_after != saved.get('sales_before', []):
                    raise ValueError('Undo did not restore the linked sale.')
                self._audit(connection, saved['inventory_id'], current['unit'], after['unit'], 'app_inventory_undo')
                self._audit_links(connection, saved['inventory_id'], sales, sales_after, None, 'app_inventory_undo')
                data = {'owner': owner, 'request_id': undo_request_id, 'operation': 'undo', 'original_request_id': request_id,
                        'inventory_id': saved['inventory_id'], 'before': current, 'after': after,
                        'sales_before': sales, 'sales_after': sales_after,
                        # A processed StockX order row added by the edit stays: it only
                        # stops a re-import and the restored unit holds that order again.
                        'processed_kept': saved.get('processed_added'),
                        'profit': {'before': _profit(current['unit']), 'after': _profit(after['unit'])},
                        'inventory_check': table_check, 'linked_check': linked_check,
                        'mirror_state': 'pending' if mode == 'mirrored' else 'not_needed'}
                self._record(connection, undo_request_id, data, 'Inventory edit undone')
                connection.commit()
                return {'scope': self.scope, **_public(data)}
            except Exception:
                connection.rollback()
                raise


def pending_sheet_before(connection, inventory_id):
    """Return the audited copied-Sheet baseline for an unchanged pending edit.

    An existing pending edit whose whole state differs is never guessed around.
    The caller must compare all copied tab cells against the returned baseline.
    """
    inventory_id = _id(inventory_id)
    current_unit = connection.execute(select(inventory_units).where(
        inventory_units.c.inventory_id == inventory_id)).mappings().one_or_none()
    if current_unit is not None and (current_unit['status'] == 'Deleted' or
            set((current_unit['sheet_pending_fields'] or '').split(',')) & {'__delete__', '__restore__'}):
        return None
    rows = connection.execute(select(activity_events.c.detail).where(
        activity_events.c.kind == 'inventory.edit_journal').order_by(activity_events.c.id.desc())).scalars()
    for detail in rows:
        try:
            saved = json.loads(detail)
        except (TypeError, ValueError):
            raise ValueError('Invalid inventory edit journal.') from None
        if saved.get('inventory_id') != inventory_id:
            continue
        if saved.get('operation') not in ('edit', 'undo'):
            raise ValueError('Invalid inventory edit journal.')
        current = IsolatedInventoryEdits._snapshot(connection, inventory_id)
        if current['unit']['sheet_sync_status'] == 'synced' and not current['unit']['sheet_pending_fields']:
            return None
        if current != saved.get('after'):
            raise ValueError('Pending edit state changed; reconcile before restarting.')
        return saved['before']['unit']
    return None
