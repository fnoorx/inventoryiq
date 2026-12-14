"""Prepared PostgreSQL job owner; never enabled by the app entry point.

This composes existing durable job claims with one session-level advisory lock.
It cannot coordinate with the previous scheduler, which does not take this
lock. A reviewed cutover must first stop and drain that writer, then supply
approved business callbacks and the exact enabled-job set. No service factory,
environment switch, or production startup wiring is provided here.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import text
from sqlalchemy.engine import Engine

from mobile_app.job_scheduler import JobResult, JobScheduler, catch_up_daily_slots
from mobile_app.order_poll_schedule import relative_order_slot
from services.app_job_runs import JobRunStore


# One stable lock identity across all future InventoryIQ job processes.
OWNER_LOCK_ID = 0x4949514A4F425331
EXPECTED_REVISION = "r24fa0b98e6c"
OWNER_LOST_SUMMARY = "Job ownership was lost. Inspect the saved run and external systems before retrying."


class PostgresJobOwner:
    """Hold a PostgreSQL session lock on one dedicated connection.

    PostgreSQL releases the lock when the session dies. Keep the connection
    private and verify its backend PID before claims and after callbacks; a
    transparent reconnect must never count as continued ownership.
    """

    def __init__(self, engine: Engine, *, lock_id: int = OWNER_LOCK_ID):
        if not isinstance(engine, Engine) or engine.dialect.name != "postgresql":
            raise ValueError("A PostgreSQL engine is required for job ownership.")
        if type(lock_id) is not int or not 0 < lock_id <= 9_223_372_036_854_775_807:
            raise ValueError("Use a positive signed PostgreSQL advisory lock ID.")
        self.engine = engine
        self.lock_id = lock_id
        self._connection = None
        self._backend_pid = None

    def acquire(self):
        if self._connection is not None:
            raise RuntimeError("InventoryIQ job ownership is already held.")
        connection = self.engine.connect()
        try:
            if connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": self.lock_id}) is not True:
                raise RuntimeError("Another InventoryIQ PostgreSQL job owner is active.")
            pid = connection.scalar(text("SELECT pg_backend_pid()"))
            if type(pid) is not int or pid <= 0:
                raise RuntimeError("InventoryIQ could not verify its PostgreSQL owner session.")
            connection.commit()
        except BaseException:
            # If a lock was acquired before a later query failed, physically
            # close the session rather than returning a locked one to the pool.
            connection.invalidate()
            connection.close()
            raise
        self._connection, self._backend_pid = connection, pid

    def verify(self):
        connection = self._connection
        if connection is None:
            raise RuntimeError("InventoryIQ job ownership is not held.")
        try:
            pid = connection.scalar(text("SELECT pg_backend_pid()"))
            connection.commit()
        except Exception:
            raise RuntimeError("InventoryIQ PostgreSQL job owner connection was lost.") from None
        if pid != self._backend_pid:
            raise RuntimeError("InventoryIQ PostgreSQL job owner session changed.")

    def close(self):
        connection = self._connection
        if connection is None:
            return
        self._connection, self._backend_pid = None, None
        try:
            if connection.scalar(text("SELECT pg_advisory_unlock(:key)"), {"key": self.lock_id}) is not True:
                raise RuntimeError("InventoryIQ job owner lock was not held at shutdown.")
            connection.commit()
        except BaseException:
            # A failed unlock must not leave a server session with this lock
            # available in SQLAlchemy's pool.
            connection.invalidate()
            raise
        finally:
            connection.close()


class PreparedProductionJobRuntime:
    """Default-off lifecycle for injected jobs, with no production wiring.

    ``previous_owner_stopped`` is an operator assertion, not proof. It cannot
    stop the previous writer. The database must already be migrated to the
    expected head; this runtime only reads the revision and job tables.
    """

    def __init__(self, callbacks, *, engine: Engine, store: JobRunStore,
                 scope: str, previous_owner_stopped: bool = False,
                 enabled: bool = False, enabled_jobs=None,
                 initial_order_poll_at: datetime | None = None, **scheduler_options):
        if scope != "production_prepared" or type(enabled) is not bool:
            raise ValueError("Use the explicit production_prepared scope and boolean enablement.")
        if enabled and previous_owner_stopped is not True:
            raise ValueError("Confirm the previous job owner is stopped before preparing jobs.")
        if enabled and enabled_jobs is None:
            raise ValueError("Supply the reviewed set of enabled business jobs.")
        if not isinstance(store, JobRunStore) or store.engine is not engine:
            raise ValueError("Use a JobRunStore bound to the same PostgreSQL engine.")
        if "slot_provider" in scheduler_options:
            raise ValueError("Production slot timing is fixed by the reviewed job policy.")
        if initial_order_poll_at is not None:
            if (not isinstance(initial_order_poll_at, datetime)
                    or initial_order_poll_at.tzinfo is None
                    or initial_order_poll_at.utcoffset() is None):
                raise ValueError("Use a reviewed timezone-aware prior order poll timestamp.")
            initial_order_poll_at = initial_order_poll_at.astimezone(timezone.utc)
        self._owner = PostgresJobOwner(engine)
        self._engine, self._store = engine, store
        self._enabled = enabled
        self._enabled_jobs = frozenset(enabled_jobs or ())
        self._initial_order_poll_at = initial_order_poll_at
        self._started = self._used = False
        self.recovered_slots = ()

        def claim(slot_id):
            self._owner.verify()
            return store.claim_slot(slot_id)

        def finish(outcome):
            self._owner.verify()
            return store.finish(outcome)

        def owned_callback(callback):
            def run():
                self._owner.verify()
                result = callback()
                try:
                    self._owner.verify()
                except RuntimeError:
                    # The callback may already have written externally. Never
                    # claim a successful or no-change result in this case.
                    return JobResult("needs_review", summary=OWNER_LOST_SUMMARY)
                return result
            return run

        def production_slots(now, *, max_start_lag):
            # Daily jobs run late within their catch-up window (busy app or a
            # restart) and are recorded once as missed after it, never silently skipped.
            slots = list(catch_up_daily_slots(now, last_claimed=store.last_claimed_at))
            if enabled_jobs is not None and "stockx_orders" in enabled_jobs:
                saved = store.last_claimed_at("stockx_orders")
                # A previous app claim can predate the reviewed legacy poll
                # after rollback. Anchor to whichever owner polled most recently.
                last = max((value for value in (saved, self._initial_order_poll_at)
                            if value is not None), default=None)
                order = relative_order_slot(now, last)
                if order is not None:
                    slots.append(order)
            return tuple(sorted(slots, key=lambda slot: (slot.due_at, slot.job_name)))

        self._scheduler = JobScheduler(
            {name: owned_callback(callback) for name, callback in callbacks.items()},
            claim_slot=claim, outcome_sink=finish,
            enabled_jobs=enabled_jobs if enabled_jobs is not None else set(),
            slot_provider=production_slots,
            **scheduler_options,
        )

    def _require_revision(self):
        with self._engine.connect() as connection:
            versions = {row[0] for row in connection.execute(text("SELECT version_num FROM alembic_version"))}
        if versions != {EXPECTED_REVISION}:
            raise RuntimeError("InventoryIQ business job schema is not at the reviewed revision.")

    def start(self):
        if self._used:
            raise RuntimeError("InventoryIQ business job runtime was already started.")
        if not self._enabled:
            raise RuntimeError("InventoryIQ business jobs are disabled.")
        self._owner.acquire()
        self._used = True
        try:
            self._require_revision()
            self._owner.verify()
            if ("stockx_orders" in self._enabled_jobs
                    and self._store.last_claimed_at("stockx_orders") is None
                    and self._initial_order_poll_at is None):
                raise RuntimeError("Review the last legacy order poll before first app ownership.")
            self.recovered_slots = tuple(self._store.mark_unresolved_for_review(owner_stopped=True))
            self._started = True
            self._scheduler.start()
        except BaseException:
            if self._started:
                self.close()
            else:
                self._owner.close()
            raise

    def state(self, now: datetime | None = None) -> dict:
        """Actual in-process owner state for the app; never read from saved runs."""
        running = self._started and self._scheduler.running
        held = False
        if running:
            try:
                self._owner.verify()
                held = True
            except RuntimeError:
                held = False
        jobs = sorted(self._enabled_jobs) if self._started else []
        return {"running": running and held, "owner": "postgres_lock" if held else "none",
                "detail": ("InventoryIQ job owner is running." if running and held else
                           "Job owner lost its database lock." if running else "No job owner is running."),
                "enabled_jobs": jobs,
                "next_repricer_at": next_repricer_at(now) if running and held and
                set(jobs) & {"repricer_morning", "repricer_evening"} else None}

    def close(self):
        if not self._started:
            return
        # A timed-out callback may still write. Retain the advisory lock until
        # stop succeeds or the process/session dies.
        self._scheduler.stop()
        try:
            self._scheduler.tick()  # Flush saved outcomes; stop prevents new work.
        finally:
            self._started = False
            self._owner.close()


def next_repricer_at(now: datetime | None = None) -> str:
    """Next 09:00 or 21:00 America/Toronto slot, as an ISO UTC timestamp."""
    from datetime import timedelta
    from mobile_app.job_scheduler import DAILY_TIMES, TORONTO

    now = (now or datetime.now(timezone.utc)).astimezone(TORONTO)
    candidates = []
    for name in ("repricer_morning", "repricer_evening"):
        hour, minute = DAILY_TIMES[name]
        for days in (0, 1):
            due = (now + timedelta(days=days)).replace(hour=hour, minute=minute, second=0, microsecond=0)
            if due > now:
                candidates.append(due)
    return min(candidates).astimezone(timezone.utc).isoformat()
