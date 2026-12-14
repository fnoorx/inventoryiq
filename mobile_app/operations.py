"""Existing job ledgers only: no service execution, initialization or migrations."""

from datetime import datetime, timezone
import re

from sqlalchemy import MetaData, Table, func, inspect, select

from mobile_app.activity import ActivityBrowser


def _timestamp(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.isoformat() if parsed.tzinfo is not None else None
    except ValueError:
        return None


def _table(connection, name, required):
    if not inspect(connection).has_table(name):
        return None
    table = Table(name, MetaData(), autoload_with=connection)
    return table if set(required) <= set(table.c.keys()) else None


class OperationsBrowser(ActivityBrowser):
    """Explicitly injected database reader; requests cannot reach Sheet or StockX."""

    def snapshot(self):
        with self._read() as connection:
            sheet = self._sheet(connection)
            repricer = self._repricer(connection)
        return {"read_only": True, "captured_at": datetime.now(timezone.utc).isoformat(),
                "sheet_sync": sheet, "repricer": repricer}

    def _sheet(self, connection):
        units = _table(connection, "inventory_units", ("inventory_id", "sheet_sync_status"))
        if units is None:
            return {"available": False, "message": "Stored Sheet sync status is unavailable for this database."}
        counts = {"synced": 0, "pending": 0, "retry_pending": 0, "unknown": 0}
        for status, count in connection.execute(select(units.c.sheet_sync_status, func.count())
                                                .group_by(units.c.sheet_sync_status)):
            counts[status if status in counts and status != "unknown" else "unknown"] += count
        # NULL and unexpected statuses need review too; never count them as synced.
        condition = (units.c.sheet_sync_status != "synced") | units.c.sheet_sync_status.is_(None)
        ids = list(connection.scalars(select(units.c.inventory_id).where(condition)
                                      .order_by(units.c.inventory_id).limit(21)))
        safe_ids = [value for value in ids[:20] if isinstance(value, str) and len(value) <= 100
                    and re.fullmatch(r"INV-(?:\d{6}|[1-9]\d{6,})", value, re.ASCII)
                    and not re.fullmatch(r"INV-0+", value)]
        result = {"available": True, "counts": counts, "pending_ids": safe_ids,
                  "more_pending": sum(counts[key] for key in ("pending", "retry_pending", "unknown")) > len(safe_ids)}
        if all(name in units.c for name in ("product_name", "size", "style_code")):
            result["products"] = {row["inventory_id"]: dict(row) for row in connection.execute(select(
                units.c.inventory_id, units.c.product_name, units.c.size, units.c.style_code
            ).where(units.c.inventory_id.in_(safe_ids))).mappings()}
        return result

    def _repricer(self, connection):
        state = _table(connection, "repricer_state", ("name", "enabled", "changed_at"))
        runs = _table(connection, "repricer_runs", ("run_id", "started_at", "finished_at", "status", "mode", "requests_made"))
        if state is None or runs is None:
            return {"available": False, "message": "Stored repricer status is unavailable for this database."}
        switch = connection.execute(select(state.c.enabled, state.c.changed_at)
                                    .where(state.c.name == "repricer")).mappings().first()
        # Match RepricerLog.switch's default, while never claiming the scheduler is running.
        enabled = True if switch is None else switch["enabled"] if switch["enabled"] in (True, False) else None
        if enabled is not None:
            enabled = bool(enabled)
        decisions = _table(connection, "repricer_decisions", ("run_id", "action", "flagged", "live_status"))
        result = []
        rows = connection.execute(select(*(runs.c[name] for name in (
            "run_id", "started_at", "finished_at", "status", "mode", "requests_made",
        ))).order_by(runs.c.started_at.desc(), runs.c.run_id.desc()).limit(10)).mappings()
        for row in rows:
            run_id = row["run_id"]
            report = None
            if decisions is not None:
                report = {"decisions": 0, "would_lower": 0, "held": 0, "flagged": 0, "unresolved_live": 0}
                groups = connection.execute(select(decisions.c.action, decisions.c.flagged,
                    decisions.c.live_status, func.count()).where(decisions.c.run_id == run_id)
                    .group_by(decisions.c.action, decisions.c.flagged, decisions.c.live_status))
                for action, flagged, live_status, count in groups:
                    report["decisions"] += count
                    report["would_lower"] += count if action == "would_lower" else 0
                    report["held"] += count if action == "hold" else 0
                    report["flagged"] += count if flagged else 0
                    report["unresolved_live"] += count if live_status in {"prepared", "submitted", "uncertain"} else 0
            result.append({
                "run_id": run_id if isinstance(run_id, str) and re.fullmatch(r"[0-9a-f]{32}", run_id) else None,
                "started_at": _timestamp(row["started_at"]), "finished_at": _timestamp(row["finished_at"]),
                "status": row["status"] if row["status"] in {"completed", "failed", "skipped", "preview"} else "unknown",
                "mode": row["mode"] if row["mode"] in {"shadow", "live"} else "unknown",
                "requests_made": row["requests_made"] if type(row["requests_made"]) is int and row["requests_made"] >= 0 else None,
                "report": report,
            })
        return {"available": True, "enabled": enabled,
                "changed_at": _timestamp(switch["changed_at"]) if switch else None, "runs": result}
