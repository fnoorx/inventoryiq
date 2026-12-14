"""The repricer's switch, run log and decision log in the database.

The switch is on unless a row says otherwise (on by default). A switch that
cannot be read counts as stopped. Each run is one row; a completed run's
decisions are saved with it in one transaction. StockX requests are counted
per UTC day (when StockX's quota resets) from the run rows.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import os
from pathlib import Path
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import func, insert, select, update

from services.database import create_database_engine
from services.database_schema import ensure_database_schema
from services.database_tables import repricer_decisions, repricer_runs, repricer_state
from services.inventory_repository import resolve_database_path


SWITCH_NAME = "repricer"
CENT = Decimal("0.01")
MONEY_COLUMNS = {
    column.name for column in repricer_decisions.columns if column.type.__class__.__name__ == "Numeric"
}
DECISION_COLUMNS = {column.name for column in repricer_decisions.columns} - {"decision_id", "run_id"}

COMPLETED = "completed"
FAILED = "failed"
SKIPPED = "skipped"
# repricer preview: logged only for its StockX requests (no decisions).
PREVIEW = "preview"
RUN_STATUSES = (COMPLETED, FAILED, SKIPPED)
UNRESOLVED_LIVE = frozenset({"prepared", "submitted", "uncertain"})
TORONTO = ZoneInfo("America/Toronto")


@dataclass(frozen=True)
class SwitchState:
    enabled: bool
    changed_by: str | None = None
    changed_at: str | None = None
    # Set when the switch could not be read; the repricer then counts as stopped.
    error: str | None = None


@dataclass(frozen=True)
class RunRecord:
    run_id: str
    trigger: str
    utc_day: str
    started_at: str
    finished_at: str | None
    status: str
    requests_made: int
    note: str | None
    mode: str = "shadow"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_run_id() -> str:
    return uuid.uuid4().hex


def money(value) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


class RepricerLog:
    @classmethod
    def for_engine(cls, engine):
        """Bind explicitly to an already prepared application database."""
        log = cls.__new__(cls)
        log.database_path, log.engine = None, engine
        return log

    def __init__(self, database_path: str | Path | None = None):
        self.database_path = resolve_database_path(database_path)
        if database_path is not None or not os.getenv("DATABASE_URL", "").strip():
            ensure_database_schema(self.database_path)
        self.engine = create_database_engine(database_path=database_path)

    def switch(self) -> SwitchState:
        try:
            with self.engine.connect() as connection:
                row = connection.execute(
                    select(repricer_state).where(repricer_state.c.name == SWITCH_NAME)
                ).mappings().first()
        except Exception as exc:
            return SwitchState(False, error=f"the on/off switch can't be read: {exc}")
        if row is None:
            return SwitchState(True)
        return SwitchState(bool(row["enabled"]), row["changed_by"], row["changed_at"])

    def set_enabled(self, enabled: bool, changed_by: str | None, now: datetime | None = None) -> None:
        values = {"enabled": enabled, "changed_by": changed_by, "changed_at": (now or utc_now()).isoformat()}
        with self.engine.begin() as connection:
            changed = connection.execute(
                update(repricer_state).where(repricer_state.c.name == SWITCH_NAME).values(**values)
            ).rowcount
            if not changed:
                connection.execute(insert(repricer_state).values(name=SWITCH_NAME, **values))

    def requests_on(self, utc_day: str) -> int:
        with self.engine.connect() as connection:
            total = connection.execute(
                select(func.coalesce(func.sum(repricer_runs.c.requests_made), 0)).where(
                    repricer_runs.c.utc_day == utc_day
                )
            ).scalar_one()
        return int(total)

    def save_run(self, run: RunRecord, decisions: list[dict] = ()) -> None:
        """The run and its decisions, in one transaction."""
        rows = []
        for record in decisions:
            row = {name: record.get(name) for name in DECISION_COLUMNS}
            for name in MONEY_COLUMNS:
                row[name] = money(row[name])
            row["flagged"] = bool(row["flagged"])
            rows.append({"decision_id": uuid.uuid4().hex, "run_id": run.run_id, **row})
        with self.engine.begin() as connection:
            connection.execute(insert(repricer_runs).values(**run.__dict__))
            if rows:
                connection.execute(insert(repricer_decisions), rows)

    def last_run(self, statuses: tuple[str, ...] | None = None) -> RunRecord | None:
        statement = select(repricer_runs).order_by(repricer_runs.c.started_at.desc()).limit(1)
        if statuses:
            statement = statement.where(repricer_runs.c.status.in_(statuses))
        with self.engine.connect() as connection:
            row = connection.execute(statement).mappings().first()
        return None if row is None else RunRecord(**dict(row))

    def last_run_by_id(self, run_id: str) -> RunRecord | None:
        with self.engine.connect() as connection:
            row = connection.execute(
                select(repricer_runs).where(repricer_runs.c.run_id == run_id)
            ).mappings().first()
        return None if row is None else RunRecord(**dict(row))

    def decisions(self, run_id: str) -> list[dict]:
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(repricer_decisions)
                .where(repricer_decisions.c.run_id == run_id)
                .order_by(repricer_decisions.c.inventory_id, repricer_decisions.c.listing_id)
            ).mappings().all()
        return [dict(row) for row in rows]

    def live_rows(self, listing_id: str) -> list[dict]:
        """Durable live outcomes for one exact listing, newest first."""
        statement = (
            select(repricer_decisions, repricer_runs.c.started_at)
            .join(repricer_runs, repricer_decisions.c.run_id == repricer_runs.c.run_id)
            .where(repricer_decisions.c.listing_id == listing_id,
                   repricer_decisions.c.live_status.is_not(None))
            .order_by(repricer_runs.c.started_at.desc())
        )
        with self.engine.connect() as connection:
            return [dict(row) for row in connection.execute(statement).mappings()]

    def live_drop_today(self, listing_id: str, now: datetime) -> Decimal:
        """Count confirmed own decreases; unresolved attempts block new writes."""
        day = now.astimezone(TORONTO).date()
        total = Decimal("0")
        for row in self.live_rows(listing_id):
            if row["live_status"] in UNRESOLVED_LIVE:
                raise RuntimeError("A prior price change is unresolved; review it before repricing this listing.")
            if row["live_status"] != "confirmed":
                continue
            when = datetime.fromisoformat(row["started_at"])
            old, new = money(row["current_ask"]), money(row["proposed"])
            if when.tzinfo is None or old is None or new is None or old <= new:
                raise RuntimeError("A confirmed price change has incomplete audit values.")
            if when.astimezone(TORONTO).date() == day:
                total += old - new
        return total

    def set_live_status(self, run_id: str, listing_id: str, expected: str | None,
                        status: str, *, operation_id: str | None = None,
                        note: str | None = None, now: datetime | None = None) -> None:
        """Advance one logged decision before or after a single external write."""
        if status not in {"prepared", "submitted", "confirmed", "failed", "uncertain", "held"}:
            raise ValueError("Invalid live repricer status.")
        condition = (repricer_decisions.c.live_status.is_(None) if expected is None
                     else repricer_decisions.c.live_status == expected)
        values = {"live_status": status,
                  "live_checked_at": (now or utc_now()).isoformat(),
                  "live_note": (note or "")[:300] or None}
        if operation_id is not None:
            values["live_operation_id"] = operation_id
        with self.engine.begin() as connection:
            count = connection.execute(
                update(repricer_decisions)
                .where(repricer_decisions.c.run_id == run_id,
                       repricer_decisions.c.listing_id == listing_id,
                       repricer_decisions.c.action == "would_lower", condition)
                .values(**values)
            ).rowcount
        if count != 1:
            raise RuntimeError("The logged price decision was not unique or changed; no write may proceed.")

    def update_request_count(self, run_id: str, requests_made: int) -> None:
        """Include live preflight, PATCH, and verification reads in the daily cap."""
        if type(requests_made) is not int or requests_made < 0:
            raise ValueError("Invalid StockX request count.")
        with self.engine.begin() as connection:
            count = connection.execute(
                update(repricer_runs)
                .where(repricer_runs.c.run_id == run_id,
                       repricer_runs.c.requests_made <= requests_made)
                .values(requests_made=requests_made)
            ).rowcount
        if count != 1:
            raise RuntimeError("The repricer request count could not be updated safely.")
