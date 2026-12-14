"""Saved repricer ledger reads for the authenticated business app.

This adapter does not construct RepricerLog: that class can initialize the
local schema and also exposes mutations. No provider, Sheet or job is called.
"""

from datetime import datetime, timezone

from sqlalchemy import func, select

from mobile_app.activity import ActivityBrowser
from mobile_app.repricer_controls import _MONEY, _current_products, _decision, _run, _time
from services.database_tables import repricer_decisions, repricer_runs, repricer_state


RUN_FIELDS = ("run_id", "started_at", "finished_at", "status", "mode", "requests_made", "trigger")
DECISION_FIELDS = (
    "decision_id", "listing_id", "inventory_id", "action", "reason", "flagged",
    "inventory_type", "floor_kind", "payout_check", "live_status", "live_operation_id",
    "live_checked_at", *_MONEY,
)
LIVE_STATUSES = ("confirmed", "held", "failed", "prepared", "submitted", "uncertain")


class BusinessRepricerReports(ActivityBrowser):
    """Read the already deployed repricer tables in a read-only transaction."""

    def status(self):
        from services.repricer_run import DAILY_REQUEST_CAP

        day = datetime.now(timezone.utc).date().isoformat()
        with self._read() as connection:
            state = connection.execute(select(repricer_state.c.enabled, repricer_state.c.changed_at)
                .where(repricer_state.c.name == "repricer")).mappings().first()
            requests = connection.scalar(select(func.coalesce(func.sum(repricer_runs.c.requests_made), 0))
                .where(repricer_runs.c.utc_day == day))
            rows = connection.execute(select(*(repricer_runs.c[name] for name in RUN_FIELDS)).order_by(
                repricer_runs.c.started_at.desc(), repricer_runs.c.run_id.desc()).limit(10)).mappings().all()
        enabled = True if state is None else state["enabled"] if state["enabled"] in (True, False) else None
        return {
            "scope": "business_readonly", "read_only": True, "controls_enabled": False,
            "enabled": enabled, "switch_available": enabled is not None,
            # A saved switch and run log cannot prove that the schedule is active.
            "scheduler_running": None, "changed_at": _time(state["changed_at"]) if state else None,
            "requests_utc_day": day, "requests_today": int(requests),
            "daily_request_cap": DAILY_REQUEST_CAP, "runs": [_run(row) for row in rows],
        }

    def report(self, run_id, after=None):
        with self._read() as connection:
            row = connection.execute(select(*(repricer_runs.c[name] for name in RUN_FIELDS)).where(
                repricer_runs.c.run_id == run_id)).mappings().first()
            if row is None:
                return None
            condition = repricer_decisions.c.run_id == run_id
            total = connection.scalar(select(func.count()).select_from(repricer_decisions).where(condition))
            live_summary = None
            if row["mode"] == "live":
                counts = dict(connection.execute(select(
                    repricer_decisions.c.live_status, func.count()
                ).where(condition, repricer_decisions.c.action == "would_lower")
                    .group_by(repricer_decisions.c.live_status)).all())
                live_summary = {name: counts.get(name, 0) for name in LIVE_STATUSES}
                live_summary["not_attempted"] = counts.get(None, 0)
                live_summary["unknown"] = sum(value for name, value in counts.items()
                                              if name is not None and name not in LIVE_STATUSES)
                live_summary["suggested_decreases"] = sum(counts.values())
                live_summary["needs_review"] = row["status"] != "completed" or any(live_summary[name] for name in (
                    "held", "failed", "prepared", "submitted", "uncertain", "not_attempted", "unknown"
                ))
            statement = select(*(repricer_decisions.c[name] for name in DECISION_FIELDS)).where(condition)
            if after is not None:
                statement = statement.where(repricer_decisions.c.decision_id > after)
            records = connection.execute(statement.order_by(
                repricer_decisions.c.decision_id).limit(101)).mappings().all()
            products = _current_products(connection, records[:100])
        return {
            "scope": "business_readonly", "read_only": True, "run": _run(row),
            "total_decisions": total, "live_summary": live_summary,
            "decisions": [{**_decision(record), **products.get(record["inventory_id"], {})} for record in records[:100]],
            "next_after": records[99]["decision_id"] if len(records) > 100 else None,
        }
