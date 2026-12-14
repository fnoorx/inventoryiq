"""Record completed service outcomes in an explicitly isolated Activity DB.

This bridge observes results; it never calls a service, starts a schedule, reads
credentials, or opens the default inventory database. It is not wired to the
bot. The caller supplies the original canonical schedule slot and timestamps
on every retry. Recording an outcome is not permission to rerun its work.
"""

from datetime import datetime
from pathlib import Path

from mobile_app.job_adapters import (
    activity_digest_result, daily_sync_result, order_sync_result, repricer_result,
)
from mobile_app.job_scheduler import JobOutcome, JobResult
from services.app_job_runs import JobRunStore, _slot_name
from services.database_config import DEFAULT_SQLITE_PATH


MAPPERS = {
    "inventory_daily": daily_sync_result,
    "stockx_orders": order_sync_result,
    "repricer_morning": repricer_result,
    "repricer_evening": repricer_result,
    "activity_digest": activity_digest_result,
}


class IsolatedJobActivity:
    """Persist sanitized job summaries, with no business-service dependencies.

    ``test_database_path`` is an explicit isolation acknowledgement. The engine
    must point to that existing SQLite file; no environment DB selection or
    migration occurs here. Callers remain responsible for supplying a separate
    test file, never a copy intended for promotion into production.
    """

    def __init__(self, engine, *, scope, test_database_path):
        if scope != "isolated_test":
            raise ValueError("Job Activity requires isolated_test scope.")
        if not test_database_path:
            raise ValueError("Supply an explicit isolated test database path.")
        path = Path(test_database_path).resolve()
        default_path = DEFAULT_SQLITE_PATH.resolve()
        is_default = path == default_path or (
            path.exists() and default_path.exists() and path.samefile(default_path)
        )
        if (engine.dialect.name != "sqlite" or not engine.url.database
                or engine.url.database == ":memory:" or engine.url.query
                or Path(engine.url.database).resolve() != path
                or is_default or not path.is_file()):
            raise ValueError("Engine must use the existing isolated test database file.")
        self._store = JobRunStore(engine)

    @staticmethod
    def _identity(slot_id, started_at, finished_at):
        name = _slot_name(slot_id)
        if any(not isinstance(value, datetime) or value.tzinfo is None
               or value.utcoffset() is None for value in (started_at, finished_at)):
            raise ValueError("Job times must be timezone-aware.")
        if finished_at < started_at:
            raise ValueError("Job finish precedes its start.")
        return name

    def _record(self, *, slot_id, name, started_at, finished_at, mapped):
        outcome = JobOutcome(
            slot_id, name, mapped.status, started_at, finished_at,
            summary=mapped.summary, detail=mapped.detail,
        )
        # A failed completion leaves a durable unresolved claim. Retry only
        # this recording call with the same result/timestamps, never the job.
        self._store.claim_slot(slot_id)
        self._store.finish(outcome)
        return outcome

    def record_result(self, *, slot_id, result, started_at, finished_at):
        """Accept existing domain results, not caller-authored Activity text.

        Mappers retain counts and fixed messages only. An incompatible result
        becomes reviewable instead of vanishing or leaking its representation.
        The stable slot ID also rejects raw provider/order IDs as run identity.
        """
        name = self._identity(slot_id, started_at, finished_at)
        try:
            mapped = MAPPERS[name](result)
        except Exception:
            mapped = JobResult("needs_review", summary="Job returned an unreadable result. Review the original run.")
        return self._record(slot_id=slot_id, name=name, started_at=started_at,
                            finished_at=finished_at, mapped=mapped)

    def record_failure(self, *, slot_id, started_at, finished_at):
        """Record a raised service failure without accepting an exception body.

        Partial external writes may have succeeded. This intentionally makes
        no rollback assertion and accepts no exception class, URL or message.
        """
        name = self._identity(slot_id, started_at, finished_at)
        return self._record(
            slot_id=slot_id, name=name, started_at=started_at, finished_at=finished_at,
            mapped=JobResult("failed", summary="Job stopped before completion. Review the original run before retrying."),
        )
