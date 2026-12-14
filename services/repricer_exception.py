"""One-listing, owner-reviewed pricing exceptions for the local rehearsal only."""
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import secrets
import uuid

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select
from services.activity_events import record_activity
from services.database_tables import activity_events
from mobile_app.workflow_storage import begin_workflow_write
from services.inventory_jobs import exclusive
from services.repricer_app import RepricerControls, _Budget, _existing_run, _request_id
from services.repricer_fees import PAYOUT_MATCH, check_listing_payout, min_ask, payout_for_ask
from services.repricer_live import _listing_matches, apply_prepared_price
from services.repricer_log import COMPLETED, FAILED, PREVIEW, RunRecord
from services.repricer_run import DAILY_REQUEST_CAP, REPRICER_REQUEST_BUDGET, decision_record, one_repricer_job, sheet_id_counts
from services.repricer_target import DAILY_DROP_LIMIT, TargetDecision, WOULD_LOWER
from services.stockx_listing_link import LINKABLE_STATUSES


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str, separators=(',', ':')).encode()).hexdigest()


class RepricerException:
    def __init__(self, *, scope, repository, log, reader_factory, sheet_factory):
        from mobile_app.preview_repricer import FakePreviewSelling
        from mobile_app.rehearsal_fakes import RehearsalWorksheet
        url = log.engine.url
        if (scope != 'business_rehearsal' or url.get_backend_name() != 'postgresql'
                or url.host != '127.0.0.1' or url.query
                or not (url.database or '').endswith('_rehearsal')
                or repository.engine.url != url or not callable(reader_factory) or not callable(sheet_factory)):
            raise ValueError('Price exceptions are available only in the local rehearsal.')
        self.scope, self.engine, self.repository, self.log = scope, log.engine, repository, log
        self.reader_factory, self.sheet_factory = reader_factory, sheet_factory
        self.reader_type, self.sheet_type = FakePreviewSelling, RehearsalWorksheet
        self.controls = RepricerControls(log)
        self.signer = URLSafeTimedSerializer(secrets.token_bytes(32), salt='rehearsal-price-exception')

    def _read(self, reader, sheet, inventory_id, proposed):
        unit = self.repository.get(inventory_id)
        if unit is None or not unit.stockx_listing_id or unit.identity_hold or unit.repricer_blocked or unit.status.strip().lower() not in LINKABLE_STATUSES or set(unit.pending_sheet_fields) & {'__delete__', '__restore__'}:
            raise ValueError('Repair or link this inventory unit before reviewing.')
        if unit.total_cost is None or unit.total_cost <= 0:
            raise ValueError('Add a valid cost before reviewing.')
        rows = sheet.get_all_values()
        if sheet_id_counts(rows).get(inventory_id, 0) != 1:
            raise ValueError('Repair the copied Sheet inventory ID before reviewing.')
        if sum(1 for candidate in self.repository.list_units() if candidate.stockx_listing_id == unit.stockx_listing_id) != 1:
            raise ValueError('Repair the duplicate listing link before reviewing.')
        matches = [x for x in reader.active_listings() if x.listing_id == unit.stockx_listing_id]
        if len(matches) != 1:
            raise ValueError('Refresh and repair the listing link before reviewing.')
        listing = matches[0]
        if (listing.problems or listing.status != 'ACTIVE' or listing.currency_code != 'CAD'
                or not listing.updated_at or listing.amount is None or not listing.product_id or not listing.variant_id
                or listing.style_code != unit.style_code or listing.size != unit.size
                or (unit.stockx_product_id and unit.stockx_product_id != listing.product_id)
                or (unit.stockx_variant_id and unit.stockx_variant_id != listing.variant_id)):
            raise ValueError('Refresh and repair the listing identity before reviewing.')
        if proposed <= 0 or proposed != proposed.to_integral_value() or proposed >= listing.amount:
            raise ValueError('Enter a positive whole-dollar ask below the current ask.')
        floor = min_ask(unit, listing.inventory_type)
        if floor.ask is None:
            raise ValueError('Repair the cost and floor before reviewing.')
        market = reader.fresh_market_data(listing.product_id, listing.variant_id)
        block = market.block_for(listing.inventory_type)
        if (market.product_id != listing.product_id or market.variant_id != listing.variant_id or market.currency_code != 'CAD'
                or market.highest_bid_unreadable or block is None or block.beat_us is None
                or (listing.inventory_type == 'STANDARD' and block.lowest_ask is None)):
            raise ValueError('Refresh the market data before reviewing.')
        if market.highest_bid is not None and proposed <= market.highest_bid:
            raise ValueError('The ask must remain above the highest bid.')
        payout = reader.listing_payout(listing.listing_id)
        check = check_listing_payout(listing.amount, listing.inventory_type, payout)
        if check.status != PAYOUT_MATCH:
            raise ValueError('Refresh or repair the listing payout before reviewing.')
        raw = reader.listing(listing.listing_id)
        if not _listing_matches(raw, listing, listing.amount):
            raise ValueError('The listing changed or has a pending operation; refresh it.')
        dropped = self.log.live_drop_today(listing.listing_id, datetime.now(timezone.utc))
        net = payout_for_ask(proposed, listing.inventory_type)
        decision = TargetDecision(listing.listing_id, inventory_id, WOULD_LOWER, current_ask=listing.amount,
            proposed=proposed, min_ask=floor.ask, beat_us=block.beat_us, lowest_ask=block.lowest_ask, highest_bid=market.highest_bid,
            reason='owner_exception', detail='Owner confirmed one-time floor or daily limit exception.')
        snap = {'unit': asdict(unit), 'sheet': rows, 'listing': asdict(listing), 'listing_raw': raw,
                'market': asdict(market), 'payout': asdict(payout), 'dropped': str(dropped), 'floor': str(floor.ask)}
        warnings = []
        if proposed < floor.ask: warnings.append('Below the minimum ask and may lose money.')
        if dropped + listing.amount - proposed > DAILY_DROP_LIMIT: warnings.append('Exceeds the daily price-drop limit.')
        if not warnings:
            raise ValueError('This ask does not need a price-rule exception.')
        return snap, unit, listing, check, decision, {'inventory_id': inventory_id, 'product_name': unit.product_name,
            'style_code': unit.style_code, 'size': unit.size, 'listing_id': listing.listing_id,
            'current_ask': str(listing.amount), 'proposed_ask': str(proposed), 'floor': str(floor.ask),
            'estimated_net': str(net), 'estimated_profit': str(net - unit.total_cost), 'warnings': warnings}

    def _reader_sheet(self, left):
        # Reserve the worst case before the first provider call. The fake reader
        # makes at most four preflight requests and nine PATCH/verification calls.
        # A crash cannot erase a reservation and permit the daily cap to be exceeded.
        reserve = 13
        if left < reserve: raise ValueError('Insufficient daily repricer request budget.')
        reader, sheet = self.reader_factory(reserve), self.sheet_factory()
        if type(reader) is not self.reader_type or type(sheet) is not self.sheet_type:
            raise ValueError('Use only the local fake seller and copied Sheet.')
        now = datetime.now(timezone.utc)
        self.log.save_run(RunRecord(uuid.uuid4().hex, 'app_exception_budget', now.date().isoformat(),
            now.isoformat(), now.isoformat(), PREVIEW, reserve, 'Reserved maximum exception requests.'))
        return _Budget(reader, reserve, writes=True), sheet

    @staticmethod
    def _price(value):
        try:
            if not isinstance(value, str) or len(value) > 20: raise ValueError()
            result = Decimal(value)
            if not result.is_finite(): raise ValueError()
            return result
        except (ValueError, InvalidOperation):
            raise ValueError('Enter a valid whole-dollar ask.')

    def review(self, *, owner, inventory_id, proposed_ask):
        if not isinstance(owner, str) or not owner: raise ValueError('Sign in to review.')
        proposed = self._price(proposed_ask)
        with exclusive('the repricer'), one_repricer_job():
            started = datetime.now(timezone.utc); day = started.date().isoformat()
            reader, sheet = self._reader_sheet(DAILY_REQUEST_CAP - self.log.requests_on(day))
            try:
                snapshot, _, _, _, _, result = self._read(reader, sheet, inventory_id, proposed)
            finally:
                self.log.save_run(RunRecord(uuid.uuid4().hex, 'app_exception_review', day, started.isoformat(),
                    datetime.now(timezone.utc).isoformat(), PREVIEW, 0, None))
            result['review_token'] = self.signer.dumps({'owner': owner, 'id': inventory_id, 'ask': str(proposed), 'hash': _digest(snapshot)})
            result['expires_in_seconds'] = 600
            return result

    @staticmethod
    def _owner(owner):
        if not isinstance(owner, str) or not owner or len(owner) > 256:
            raise ValueError('Sign in to view this request.')
        return _digest({'owner': owner})

    def status(self, *, owner, request_id):
        _request_id(request_id)
        owner_key = self._owner(owner)
        with self.log.engine.connect() as connection:
            journal = connection.execute(select(activity_events.c.detail).where(
                activity_events.c.event_key == f'repricer-exception:{request_id}:claim',
                activity_events.c.kind == 'repricer.exception_journal')).scalar_one_or_none()
        if journal is None: return None
        binding = json.loads(journal)
        if binding.get('owner') != owner_key: return None
        run = _existing_run(self.log, request_id)
        rows = self.log.decisions(request_id) if run is not None and run['trigger'] == 'app_exception' else []
        live = rows[0]['live_status'] if len(rows) == 1 else None
        status = {'confirmed': 'confirmed', 'failed': 'failed', 'held': 'held',
                  'prepared': 'needs_review', 'submitted': 'needs_review', 'uncertain': 'needs_review'}.get(live, 'needs_review')
        return {'request_id': request_id, 'status': status, 'live_status': live,
                'inventory_id': binding['inventory_id']}

    @contextmanager
    def _write_guard(self, sheet):
        # Real rehearsal writes share a PostgreSQL table lock with all app
        # inventory edits. Keep the copied Sheet stable over the same interval.
        sheet_lock = sheet._book._lock if type(sheet) is self.sheet_type and hasattr(sheet, '_book') else nullcontext()
        if self.log.engine.dialect.name != 'postgresql':
            # Isolated SQLite unit tests use separate synthetic connections.
            with sheet_lock:
                yield
            return
        with self.log.engine.begin() as connection:
            begin_workflow_write(connection)
            connection.exec_driver_sql('LOCK TABLE repricer_app_controls, repricer_state IN SHARE ROW EXCLUSIVE MODE')
            with sheet_lock:
                yield

    def confirm(self, *, owner, request_id, review_token, acknowledge_exception):
        _request_id(request_id)
        if acknowledge_exception is not True: raise ValueError('Confirm the price-rule exception.')
        try:
            if not isinstance(review_token, str) or len(review_token) > 3000: raise ValueError()
            review = self.signer.loads(review_token)
            if review['owner'] != owner: raise ValueError()
        except (BadSignature, ValueError, KeyError, TypeError):
            raise ValueError('Review expired or is invalid. Review again.')
        owner_key = self._owner(owner)
        token_hash = _digest({'owner': owner, 'review': review})
        note = 'Owner exception ' + token_hash
        with exclusive('the repricer'), one_repricer_job():
            previous = self.status(owner=owner, request_id=request_id)
            if previous is not None:
                with self.log.engine.connect() as connection:
                    journal = connection.execute(select(activity_events.c.detail).where(
                        activity_events.c.event_key == f'repricer-exception:{request_id}:claim')).scalar_one()
                if json.loads(journal).get('token') != token_hash:
                    raise ValueError('This request ID belongs to another action.')
                return {**previous, 'repeated': True}
            existing = _existing_run(self.log, request_id)
            if existing:
                if existing['trigger'] != 'app_exception' or existing['note'] != note:
                    raise ValueError('This request ID belongs to another action.')
                return {'request_id': request_id, 'repeated': True, 'decisions': self.log.decisions(request_id)}
            try:
                self.signer.loads(review_token, max_age=600)
            except BadSignature:
                raise ValueError('Review expired. Review again.')
            reason = self.controls.active_block_reason()
            if reason: raise ValueError(reason)
            started = datetime.now(timezone.utc); day = started.date().isoformat()
            reader, sheet = self._reader_sheet(DAILY_REQUEST_CAP - self.log.requests_on(day))
            saved = False
            try:
                with self._write_guard(sheet):
                    snap, unit, listing, check, decision, _ = self._read(reader, sheet, review['id'], self._price(review['ask']))
                    if _digest(snap) != review['hash']: raise ValueError('Inventory, Sheet or listing changed. Review again.')
                    if reader.limit - reader.requests_made < 9:
                        raise ValueError('Insufficient request budget to verify a price change.')
                    reason = self.controls.active_block_reason()
                    if reason: raise ValueError(reason)
                    with self.log.engine.begin() as connection:
                        record_activity(connection, event_key=f'repricer-exception:{request_id}:claim',
                            kind='repricer.exception_journal', status='started', severity='info',
                            title='Price exception journal', summary='Reviewed price exception claimed.',
                            detail=json.dumps({'owner': owner_key, 'token': token_hash, 'inventory_id': unit.inventory_id}))
                        record_activity(connection, event_key=f'repricer-exception:{request_id}:started',
                            kind='repricer.exception', status='started', severity='info',
                            title='One-time price exception started',
                            summary=f'{unit.product_name[:180]} - {unit.size[:40]} ({unit.inventory_id}): check request status before retrying.', action_url='/operations')
                    self.log.save_run(RunRecord(request_id, 'app_exception', day, started.isoformat(), datetime.now(timezone.utc).isoformat(),
                        COMPLETED, 0, note, mode='live'), [decision_record(decision, listing, unit, check)])
                    saved = True
                    reason = self.controls.active_block_reason()
                    if reason:
                        self.log.set_live_status(request_id, listing.listing_id, None, 'held', note=reason)
                        return {'request_id': request_id, 'repeated': False, 'status': 'held'}
                    outcomes = []
                    apply_prepared_price(run_id=request_id, listing_id=listing.listing_id, inventory_id=unit.inventory_id,
                        decision=decision, prior=listing, reader=reader, log=self.log, outcomes=outcomes)
                    live_status = outcomes[0].status
                    event_status = {'confirmed': 'succeeded', 'failed': 'failed', 'held': 'failed'}.get(live_status, 'needs_review')
                    with self.log.engine.begin() as connection:
                        record_activity(connection, event_key=f'repricer-exception:{request_id}:result',
                            kind='repricer.exception', status=event_status,
                            severity='info' if event_status == 'succeeded' else 'warning',
                            title='One-time price exception',
                            summary=f'{unit.product_name[:180]} - {unit.size[:40]} ({unit.inventory_id}): price exception {event_status.replace("_", " ") }.',
                            detail='Review the repricer record before any further price change.', action_url='/operations')
                    return {'request_id': request_id, 'repeated': False, 'status': live_status}
            finally:
                if not saved: self.log.save_run(RunRecord(uuid.uuid4().hex, 'app_exception_read', day, started.isoformat(),
                    datetime.now(timezone.utc).isoformat(), FAILED, 0, None))
