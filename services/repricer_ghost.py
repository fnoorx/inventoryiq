"""Pure Ghost decisions using explicitly supplied read-only dependencies."""
import logging
import re
from datetime import datetime, timezone

from sqlalchemy import select
from services.database_tables import repricer_runs
from services.inventory_jobs import exclusive
from services.repricer_log import RunRecord
from services import repricer_run
from services.stockx_selling import StockxBudgetExceeded, StockxReadError


logger = logging.getLogger(__name__)


class _ReadOnlyBudget:
    """Limit and count provider calls, including paginated requests and retries."""
    def __init__(self, reader, limit):
        self.__reader = reader
        self.limit = limit
        self.requests_made = 0

    def _read(self, method, *args):
        if self.requests_made >= self.limit:
            raise StockxBudgetExceeded("Ghost request budget reached.")
        reader = self.__reader
        before = reader.requests_made
        old_max = getattr(reader, "max_requests", None)
        if old_max is not None:
            reader.max_requests = min(old_max, before + self.limit - self.requests_made)
        try:
            return getattr(reader, method)(*args)
        finally:
            if old_max is not None:
                reader.max_requests = old_max
            self.requests_made += max(1, reader.requests_made - before)

    def active_listings(self):
        return self._read("active_listings")

    def market_data(self, product_id, variant_id):
        return self._read("market_data", product_id, variant_id)

    def listing_payout(self, listing_id):
        return self._read("listing_payout", listing_id)

    def listing(self, listing_id):
        return self._read("listing", listing_id)

    def listing_operation(self, listing_id, operation_id):
        return self._read("listing_operation", listing_id, operation_id)


GHOST_TRIGGERS = frozenset({"app_ghost", "app_schedule_ghost", "app_active_review"})


def run_ghost(request_id, *, reader, repository, sheet, log, now=None, trigger="app_ghost", verify_attempts=None):
    """Save one idempotent Ghost run; no linking, Sheet or price writes.

    ``app_active_review`` saves the read-only proposal shown before a manual
    Active confirmation; ``app_schedule_ghost`` is a scheduled Ghost slot.
    """
    if trigger not in GHOST_TRIGGERS:
        raise ValueError("Unknown Ghost trigger.")
    if not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id, re.ASCII):
        raise ValueError("A 32-character lowercase request UUID is required.")
    if any(item is None for item in (reader, repository, sheet, log)):
        raise ValueError("Explicit reader, repository, Sheet and log are required.")
    with exclusive("the repricer"), repricer_run.one_repricer_job():
        with log.engine.connect() as connection:
            existing = connection.execute(select(repricer_runs).where(
                repricer_runs.c.run_id == request_id)).mappings().first()
        if existing is not None:
            if existing["trigger"] != trigger:
                raise ValueError("Request UUID already belongs to another run.")
            return request_id
        started = now or datetime.now(timezone.utc)
        if started.tzinfo is None:
            raise ValueError("Ghost run time must have a time zone.")
        started = started.astimezone(timezone.utc)
        day = started.date().isoformat()
        left = max(0, repricer_run.DAILY_REQUEST_CAP - log.requests_on(day))
        safe_reader = _ReadOnlyBudget(reader, min(repricer_run.REPRICER_REQUEST_BUDGET, left))
        records = []
        if not left:
            status, note = "skipped", "Ghost daily request budget used; no reads performed."
        else:
            stage = "reading the Sales Sheet"
            try:
                if verify_attempts is not None:
                    stage = "verifying earlier StockX operations"
                    verify_attempts(safe_reader)
                    stage = "reading the Sales Sheet"
                counts = repricer_run.sheet_id_counts(sheet.get_all_values())
                stage = "building price decisions"
                preview = repricer_run.decide_listings(safe_reader, repository, counts)
                stage = "preparing the run report"
                records = preview.records()
                status, note = "completed", "Ghost decisions only; no inventory, Sheet or price writes."
            except Exception as error:
                stockx_status = error.status_code if isinstance(error, StockxReadError) else None
                logger.warning("Repricer preview failed while %s (trigger=%s, run_id=%s, requests=%d, error=%s, stockx_status=%s)",
                               stage, trigger, request_id, safe_reader.requests_made, type(error).__name__, stockx_status)
                status, note = "failed", "Ghost decision read failed; no inventory, Sheet or price writes."
        log.save_run(RunRecord(request_id, trigger, day, started.isoformat(),
                               datetime.now(timezone.utc).isoformat(), status,
                               safe_reader.requests_made, note, mode="shadow"), records)
        return request_id
