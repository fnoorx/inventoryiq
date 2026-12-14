"""InventoryIQ-owned repricer controls and Active runs.

Persistent controls (shared database, survive restarts):

* schedule mode ``off`` / ``ghost`` / ``active``; no saved row means ``ghost``.
* pause ``paused`` / ``running``. Pause blocks every manual and scheduled price
  write but still allows Ghost reports. With no saved app row, pause follows the
  legacy legacy switch (stopped or unreadable counts as paused), so a handoff
  never silently resumes a repricer the owner had stopped.

Every change names the version it was reviewed against (expected-old-value
check) and a durable request ID; the old value is journaled.

Manual Active is two steps: a read-only review (a saved Ghost-style run) and a
separate confirmation. Confirmation reads everything again, attempts only the
exact reviewed decreases that are still proposed unchanged, and then applies
the existing guarded per-listing preflight, single PATCH and verification. Any
unresolved attempt (prepared/submitted/uncertain) blocks all Active writes
until it is rechecked; nothing is replayed automatically.

The scheduled Active slot uses the existing guarded scheduled run (linking, Min
Ask Sheet column and price decreases) with the app controls replacing the
legacy switch. Ghost changes no inventory, listing link, Sheet cell or ask.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import re
import time
import uuid

from sqlalchemy import func, insert, select, update

from services.database_tables import (
    repricer_app_controls, repricer_control_changes, repricer_decisions, repricer_runs,
)
from services.inventory_jobs import exclusive
from services.repricer_ghost import run_ghost
from services.repricer_live import _unsettled_operation, apply_live_prices
from services.repricer_log import COMPLETED, FAILED, SKIPPED, UNRESOLVED_LIVE, RunRecord, money
from services import repricer_run
from services.repricer_target import HOLD, WOULD_LOWER
from services.stockx_selling import StockxBudgetExceeded, StockxReadError


SCHEDULE_MODES = ("off", "ghost", "active")
PAUSE_VALUES = ("running", "paused")
CONTROLS = {"schedule_mode": SCHEDULE_MODES, "pause": PAUSE_VALUES}
DEFAULT_SCHEDULE_MODE = "ghost"
CHANGED_SINCE_REVIEW = "changed_since_review"
# Fresh market + listing + one PATCH + up to five operation and three listing
# verification reads. A listing is never started without this much budget, so
# a budget stop cannot interrupt a write between PATCH and verification.
_WRITE_RESERVE = 10
_REQUEST_ID = re.compile(r"[0-9a-f]{32}", re.ASCII)


class StaleControl(RuntimeError):
    """The control changed since the owner reviewed it."""


class RequestConflict(ValueError):
    """A request ID was reused with different content."""


def _now_text(now=None):
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()


def _request_id(value):
    if not isinstance(value, str) or not _REQUEST_ID.fullmatch(value):
        raise ValueError("A 32-character lowercase request UUID is required.")
    return value


class RepricerControls:
    """Schedule mode and pause, stored beside the repricer ledger."""

    def __init__(self, log):
        if log is None:
            raise ValueError("Supply the repricer log bound to the shared database.")
        self.log = log
        self.engine = log.engine

    def state(self) -> dict:
        with self.engine.connect() as connection:
            rows = {row["name"]: row for row in connection.execute(
                select(repricer_app_controls)).mappings()}
            unresolved = connection.scalar(select(func.count()).select_from(repricer_decisions).where(
                repricer_decisions.c.live_status.in_(sorted(UNRESOLVED_LIVE))))
        mode_row, pause_row = rows.get("schedule_mode"), rows.get("pause")
        if mode_row is not None and mode_row["value"] not in SCHEDULE_MODES:
            raise RuntimeError("Saved repricer schedule mode is invalid.")
        if pause_row is not None and pause_row["value"] not in PAUSE_VALUES:
            raise RuntimeError("Saved repricer pause state is invalid.")
        if pause_row is None:
            legacy = self.log.switch()
            paused, pause_source = (not legacy.enabled or legacy.error is not None), "legacy_switch"
        else:
            paused, pause_source = pause_row["value"] == "paused", "app"
        return {
            "schedule_mode": mode_row["value"] if mode_row else DEFAULT_SCHEDULE_MODE,
            "schedule_mode_source": "app" if mode_row else "default",
            "schedule_version": mode_row["version"] if mode_row else 0,
            "schedule_changed_at": mode_row["changed_at"] if mode_row else None,
            "paused": paused, "pause_source": pause_source,
            "pause_version": pause_row["version"] if pause_row else 0,
            "pause_changed_at": pause_row["changed_at"] if pause_row else None,
            "unresolved_attempts": int(unresolved),
        }

    def active_block_reason(self) -> str | None:
        """Why no price may be written now, read fresh; None to go ahead."""
        try:
            state = self.state()
        except Exception:
            return "Repricer controls could not be read."
        if state["paused"]:
            return "Active repricing is paused."
        if state["unresolved_attempts"]:
            return "A price change needs review before more Active writes."
        return None

    def change(self, name, value, *, expected_version, request_id, changed_by, now=None) -> dict:
        """Confirm one reviewed change; idempotent by request ID."""
        _request_id(request_id)
        if name not in CONTROLS or value not in CONTROLS[name]:
            raise ValueError("Choose a known repricer control value.")
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("Supply the reviewed control version.")
        if not isinstance(changed_by, str) or not changed_by.strip():
            raise ValueError("Record who confirmed the change.")
        with self.engine.begin() as connection:
            prior = connection.execute(select(repricer_control_changes).where(
                repricer_control_changes.c.request_id == request_id)).mappings().first()
            if prior is not None:
                if prior["name"] != name or prior["new_value"] != value or prior["old_version"] != expected_version:
                    raise RequestConflict("This request ID already confirmed a different change.")
                return {"name": name, "value": value, "version": prior["new_version"], "repeated": True}
        state = self.state()
        version_key = "schedule_version" if name == "schedule_mode" else "pause_version"
        old = state["schedule_mode"] if name == "schedule_mode" else ("paused" if state["paused"] else "running")
        if state[version_key] != expected_version:
            raise StaleControl("The control changed since review; reload and confirm again.")
        stamp = _now_text(now)
        new_version = expected_version + 1
        values = {"value": value, "version": new_version, "request_id": request_id,
                  "changed_by": changed_by.strip()[:200], "changed_at": stamp}
        with self.engine.begin() as connection:
            if expected_version == 0:
                exists = connection.execute(select(repricer_app_controls.c.name).where(
                    repricer_app_controls.c.name == name)).first()
                if exists is not None:
                    raise StaleControl("The control changed since review; reload and confirm again.")
                connection.execute(insert(repricer_app_controls).values(name=name, **values))
            else:
                count = connection.execute(update(repricer_app_controls).where(
                    repricer_app_controls.c.name == name,
                    repricer_app_controls.c.version == expected_version).values(**values)).rowcount
                if count != 1:
                    raise StaleControl("The control changed since review; reload and confirm again.")
            connection.execute(insert(repricer_control_changes).values(
                request_id=request_id, name=name, old_value=old, new_value=value,
                old_version=expected_version, new_version=new_version,
                changed_by=values["changed_by"], changed_at=stamp))
        return {"name": name, "value": value, "version": new_version, "repeated": False, "old_value": old}


class _Budget:
    """Count every provider request for this run and expose only named methods."""

    READS = frozenset({"active_listings", "market_data", "listing_payout"})
    WRITES = frozenset({"fresh_market_data", "listing", "update_listing_once", "listing_operation"})

    def __init__(self, reader, limit, *, writes=False):
        self._reader, self.limit, self.requests_made = reader, limit, 0
        self._allowed = self.READS | (self.WRITES if writes else frozenset())

    def __getattr__(self, name):
        if name.startswith("_") or name not in self._allowed:
            raise AttributeError(name)
        reader = self._reader

        def call(*args):
            remaining = self.limit - self.requests_made
            # Starting a listing's preflight needs room to finish verifying it.
            needed = _WRITE_RESERVE if name == "fresh_market_data" else 1
            if remaining < needed:
                raise StockxBudgetExceeded("Repricer request budget reached.")
            before = reader.requests_made
            try:
                return getattr(reader, name)(*args)
            finally:
                self.requests_made += max(1, reader.requests_made - before)
        return call


def _existing_run(log, run_id):
    with log.engine.connect() as connection:
        return connection.execute(select(repricer_runs).where(
            repricer_runs.c.run_id == run_id)).mappings().first()


def review_key(record) -> tuple[str, str, str, str]:
    """Identity of one reviewed decrease: listing, unit, old ask and new ask."""
    return (record["listing_id"], record["inventory_id"],
            format(money(record["current_ask"]), ".2f"), format(money(record["proposed"]), ".2f"))


def review_active(request_id, *, reader, repository, sheet, log, now=None) -> list[dict]:
    """Save a read-only proposal for manual Active and return its decreases."""
    _request_id(request_id)
    run_ghost(request_id, reader=reader, repository=repository, sheet=sheet, log=log,
              now=now, trigger="app_active_review", verify_attempts=lambda budget: _verify_saved_operations(log, budget))
    run = _existing_run(log, request_id)
    if run is None or run["status"] != COMPLETED:
        return []
    return [{"listing_id": row["listing_id"], "inventory_id": row["inventory_id"],
             "current_ask": format(money(row["current_ask"]), ".2f"),
             "proposed": format(money(row["proposed"]), ".2f"),
             "min_ask": None if row["min_ask"] is None else format(money(row["min_ask"]), ".2f"),
             "style_code": row["style_code"], "size": row["size"], "product_name": row["product_name"]}
            for row in log.decisions(request_id)
            if row["action"] == WOULD_LOWER and row["inventory_id"] and row["current_ask"] is not None
            and row["proposed"] is not None]


def confirm_active(request_id, *, review_run_id, reviewed, reader, repository, sheet, log,
                   controls, now=None, sleep=time.sleep) -> str:
    """Attempt only the reviewed decreases after fresh checks; returns the run ID.

    ``reviewed`` is the set of :func:`review_key` tuples the owner confirmed.
    """
    _request_id(request_id)
    _request_id(review_run_id)
    if request_id == review_run_id:
        raise ValueError("Confirmation needs its own request ID.")
    if not isinstance(controls, RepricerControls) or controls.log is not log:
        raise ValueError("Supply the controls bound to this repricer log.")
    reviewed = frozenset(reviewed)
    if not reviewed or not all(isinstance(key, tuple) and len(key) == 4 for key in reviewed):
        raise ValueError("Confirm at least one reviewed decrease.")
    with exclusive("the repricer"), repricer_run.one_repricer_job():
        existing = _existing_run(log, request_id)
        if existing is not None:
            if existing["trigger"] != "app_active":
                raise RequestConflict("Request UUID already belongs to another run.")
            return request_id
        review = _existing_run(log, review_run_id)
        if review is None or review["trigger"] != "app_active_review" or review["status"] != COMPLETED:
            raise ValueError("The reviewed proposal was not found.")
        started = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        day = started.date().isoformat()
        note = f"Manual Active confirmed from review {review_run_id}."

        def save(status, text, records=(), requests=0):
            log.save_run(RunRecord(request_id, "app_active", day, started.isoformat(), _now_text(),
                                   status, requests, text[:300], mode="live"), list(records))

        blocked = controls.active_block_reason()
        if blocked is not None:
            save(SKIPPED, f"{blocked} No reads or price writes.")
            return request_id
        left = repricer_run.DAILY_REQUEST_CAP - log.requests_on(day)
        if left <= 0:
            save(SKIPPED, "Daily repricer request budget used; no reads or price writes.")
            return request_id
        budget = _Budget(reader, min(repricer_run.REPRICER_REQUEST_BUDGET, left), writes=True)
        try:
            preview = repricer_run.decide_listings(
                budget, repository, repricer_run.sheet_id_counts(sheet.get_all_values()))
        except Exception:
            save(FAILED, "Fresh Active read failed; no price writes.", requests=budget.requests_made)
            return request_id
        decisions = []
        for decision in preview.decisions:
            if decision.action == WOULD_LOWER:
                record = repricer_run.decision_record(decision, preview.listings.get(decision.listing_id),
                                                      preview.units_by_listing.get(decision.listing_id), None)
                if record["inventory_id"] is None or review_key(record) not in reviewed:
                    decision = replace(decision, action=HOLD, reason=CHANGED_SINCE_REVIEW, proposed=None,
                                       detail="Not in the confirmed review, or changed since it.")
            decisions.append(decision)
        preview.decisions = decisions
        save(COMPLETED, note, preview.records(), budget.requests_made)
        try:
            apply_live_prices(
                run_id=request_id, preview=preview, reader=budget, repository=repository,
                sheet=sheet, log=log, should_stop=controls.active_block_reason, sleep=sleep)
        finally:
            log.update_request_count(request_id, budget.requests_made)
    return request_id


def scheduled_slot_request_id(slot_id: str) -> str:
    """Stable request ID per scheduled slot, so a recovered slot never runs twice."""
    if not isinstance(slot_id, str) or not slot_id:
        raise ValueError("A scheduled slot ID is required.")
    return uuid.uuid5(uuid.NAMESPACE_URL, f"inventoryiq-repricer:{slot_id}").hex


def run_scheduled_slot(slot_id, *, controls, ghost, active, active_approved: bool):
    """Run one 09:00/21:00 slot according to the saved schedule mode.

    ``ghost(request_id)`` runs a scheduled Ghost; ``active(write_gate)`` runs the
    existing guarded scheduled live run. Returns ``(kind, value, held_reason)``.
    """
    if type(active_approved) is not bool:
        raise ValueError("Active approval must be an explicit boolean.")
    state = controls.state()
    mode = state["schedule_mode"]
    if mode == "off":
        return "off", None, None
    request_id = scheduled_slot_request_id(slot_id)
    if mode == "ghost":
        return "ghost", ghost(request_id), None
    held = None if active_approved else "Active writes are not approved for this job owner."
    held = held or controls.active_block_reason()
    if held is not None:
        return "ghost", ghost(request_id), held
    return "active", active(controls.active_block_reason), None


RECHECK_CHOICES = frozenset({"old_ask_unchanged", "new_ask_seen"})
PREVIEW_RECHECK_LIMIT = 3


def _verify_saved_operations(log, reader):
    with log.engine.connect() as connection:
        rows = connection.execute(select(repricer_decisions).where(
            repricer_decisions.c.action == WOULD_LOWER,
            repricer_decisions.c.live_status.in_(sorted(UNRESOLVED_LIVE)),
            repricer_decisions.c.live_operation_id.is_not(None),
        ).order_by(repricer_decisions.c.live_checked_at, repricer_decisions.c.run_id,
                   repricer_decisions.c.listing_id).limit(PREVIEW_RECHECK_LIMIT)).mappings().all()
    for row in rows:
        # Keep enough budget for the preview and avoid making it depend on an unavailable recheck.
        if reader.limit - reader.requests_made < 4:
            break
        try:
            _check_attempt(row, reader, log, accept_observed=None)
        except StockxReadError:
            break


def recheck_attempt(run_id, listing_id, *, reader, log, accept_observed=None) -> dict:
    """Read one unresolved attempt back from StockX; never sends another PATCH.

    A verified new ask with our operation becomes ``confirmed``; a FAILED
    operation becomes ``failed``. Owner acceptance of weaker evidence is
    bound to the specific observation and requires it to still match.
    """
    if accept_observed is not None and (
            not isinstance(accept_observed, str) or accept_observed not in RECHECK_CHOICES):
        raise ValueError("Choose the specific StockX observation to record.")
    with log.engine.connect() as connection:
        row = connection.execute(select(repricer_decisions).where(
            repricer_decisions.c.run_id == run_id, repricer_decisions.c.listing_id == listing_id,
            repricer_decisions.c.action == WOULD_LOWER)).mappings().first()
    if row is None or row["live_status"] not in UNRESOLVED_LIVE:
        raise ValueError("That attempt is not awaiting review.")
    budget = _Budget(reader, 3, writes=True)
    return _check_attempt(row, budget, log, accept_observed=accept_observed)


def _observe_attempt(reader, listing_id, operation_id, old, proposed):
    listing_error = None
    try:
        raw = reader.listing(listing_id)
    except StockxBudgetExceeded:
        raise
    except StockxReadError as error:
        raw, listing_error = None, error

    last = raw.get("lastOperation") if isinstance(raw, dict) else None
    amount = None
    if (isinstance(raw, dict) and raw.get("listingId") == listing_id and raw.get("currencyCode") == "CAD"
            and not _unsettled_operation(last, operation_id)):
        try:
            amount = money(Decimal(str(raw.get("amount"))))
        except (InvalidOperation, TypeError):
            pass
    latest_succeeded = (isinstance(last, dict) and operation_id and last.get("operationId") == operation_id
                        and last.get("listingId", listing_id) == listing_id
                        and last.get("operationType", "UPDATE") == "UPDATE"
                        and last.get("operationStatus") == "SUCCEEDED")
    if amount is not None and amount == proposed and latest_succeeded:
        return "new_ask_verified"

    operation_status = None
    if operation_id:
        try:
            operation = reader.listing_operation(listing_id, operation_id)
        except StockxBudgetExceeded:
            raise
        except StockxReadError:
            operation = None
        if (isinstance(operation, dict) and operation.get("listingId") == listing_id
                and operation.get("operationId") == operation_id
                and operation.get("operationType", "UPDATE") == "UPDATE"):
            operation_status = operation.get("operationStatus")
    if operation_status == "FAILED" and not latest_succeeded:
        return "operation_failed"
    if listing_error is not None:
        raise listing_error
    if amount is None or operation_status in {"PENDING", "FAILED"}:
        return "unknown"
    if amount == proposed:
        return "new_ask_verified" if operation_status == "SUCCEEDED" else "new_ask_seen"
    if amount == old and operation_status != "SUCCEEDED" and not latest_succeeded:
        return "old_ask_unchanged"
    return "unknown"


def _check_attempt(row, reader, log, *, accept_observed):
    run_id, listing_id = row["run_id"], row["listing_id"]
    observed = _observe_attempt(reader, listing_id, row["live_operation_id"],
                                money(row["current_ask"]), money(row["proposed"]))
    status = row["live_status"]
    if observed == "new_ask_verified":
        log.set_live_status(run_id, listing_id, status, "confirmed",
                            note="Owner recheck verified the StockX operation and new ask.")
        status = "confirmed"
    elif observed == "operation_failed":
        log.set_live_status(run_id, listing_id, status, "failed",
                            note="Owner recheck found StockX rejected the operation.")
        status = "failed"
    elif observed == "old_ask_unchanged" and accept_observed == observed:
        log.set_live_status(run_id, listing_id, status, "failed",
                            note="Owner reviewed: old ask unchanged and no pending operation.")
        status = "failed"
    elif observed == "new_ask_seen" and accept_observed == observed:
        log.set_live_status(run_id, listing_id, status, "confirmed",
                            note="Owner reviewed: proposed ask present without a matching operation ID.")
        status = "confirmed"
    return {"run_id": run_id, "listing_id": listing_id, "observed": observed, "live_status": status,
            "requests_made": reader.requests_made}
