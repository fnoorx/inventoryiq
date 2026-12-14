"""Opt-in isolated repricer preview; never construct live service dependencies.

The caller must bind the reader to synthetic data, the repository/log to a test
database and the Sheet to a fake or copy. Scope acknowledges that isolation;
it cannot make an arbitrary injected production dependency safe.
"""

import hmac
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
import secrets
import threading
import time

from flask import jsonify, request, session


_RUN_ID = re.compile(r"[0-9a-f]{32}", re.ASCII)
_REASONS = frozenset({
    "already_lowest", "not_leader", "missing_market_data", "bad_market_data", "unsupported_type",
    "not_active", "listing_problems", "no_linked_unit", "no_floor", "wrong_currency", "below_floor",
    "no_lower_price", "daily_limit", "at_or_below_bid", "fee_mismatch", "payout_not_checked",
    "own_ask_unknown", "unit_not_available", "not_in_sheet", "identity_hold",
})
_MONEY = ("current_ask", "beat_us", "lowest_ask", "highest_bid", "my_lowest_ask", "floor",
          "total_cost", "min_ask", "target", "proposed", "stockx_payout", "formula_payout", "proposed_payout")


def _current_products(connection, records):
    """Best-effort current names for a saved ledger, including older schemas."""
    from sqlalchemy import inspect, select
    from services.database_tables import inventory_units

    ids = {record["inventory_id"] for record in records if record["inventory_id"]}
    if not ids:
        return {}
    try:
        # A failed optional lookup must not invalidate the surrounding read on
        # PostgreSQL. The savepoint does not change any stored data.
        with connection.begin_nested():
            inspector = inspect(connection)
            if not inspector.has_table("inventory_units"):
                return {}
            columns = {column["name"] for column in inspector.get_columns("inventory_units")}
            if "inventory_id" not in columns:
                return {}
            fields = [key for key in ("product_name", "style_code", "size") if key in columns]
            if not fields:
                return {}
            rows = connection.execute(select(inventory_units.c.inventory_id,
                *(inventory_units.c[key] for key in fields)).where(
                    inventory_units.c.inventory_id.in_(ids))).mappings().all()
            return {item["inventory_id"]: dict(item) for item in rows}
    except Exception:
        return {}


def _time(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.isoformat() if parsed.tzinfo is not None else None
    except (ValueError, TypeError):
        return None


def _identifier(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value, re.ASCII) else None


def _amount(value):
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
        return format(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), ".2f") if amount.is_finite() and abs(amount) < Decimal("10000000000") else None
    except (InvalidOperation, ValueError):
        return None


def _run(row):
    return {"run_id": row["run_id"] if isinstance(row["run_id"], str) and _RUN_ID.fullmatch(row["run_id"]) else None,
            "ghost": row.get("trigger") == "app_ghost",
            "started_at": _time(row["started_at"]), "finished_at": _time(row["finished_at"]),
            "status": row["status"] if row["status"] in {"completed", "failed", "skipped", "preview"} else "unknown",
            "mode": row["mode"] if row["mode"] in {"shadow", "live"} else "unknown",
            "requests_made": row["requests_made"] if type(row["requests_made"]) is int and row["requests_made"] >= 0 else None}


def _decision(row):
    inventory_id = row["inventory_id"]
    return {
        "decision_id": row["decision_id"], "listing_id": _identifier(row["listing_id"]),
        "inventory_id": inventory_id if isinstance(inventory_id, str)
        and re.fullmatch(r"INV-(?:\d{6}|[1-9]\d{6,})", inventory_id, re.ASCII)
        and not re.fullmatch(r"INV-0+", inventory_id) else None,
        "action": row["action"] if row["action"] in {"hold", "would_lower"} else "unknown",
        "reason": row["reason"] if row["reason"] in _REASONS else None,
        "flagged": bool(row["flagged"]),
        "inventory_type": row["inventory_type"] if row["inventory_type"] in {"STANDARD", "FLEX"} else None,
        "floor_kind": row["floor_kind"] if row["floor_kind"] in {"cost", "override"} else None,
        "payout_check": row["payout_check"] if row["payout_check"] in {"match", "mismatch", "no_payout", "no_fee_model"} else None,
        "live_status": row["live_status"] if row["live_status"] in {"prepared", "submitted", "confirmed", "failed", "uncertain", "held"} else None,
        "live_operation_id": _identifier(row["live_operation_id"]),
        "live_checked_at": _time(row["live_checked_at"]),
        **{name: _amount(row[name]) for name in _MONEY},
    }


class _BudgetReader:
    """Expose only reads; count this invocation rather than cumulative fake usage."""

    def __init__(self, reader, limit):
        self.reader, self.limit, self.requests_made = reader, limit, 0

    def _read(self, method, *args):
        from services.stockx_selling import StockxBudgetExceeded

        if self.requests_made >= self.limit:
            raise StockxBudgetExceeded("Isolated test request budget reached.")
        before = self.reader.requests_made
        try:
            return getattr(self.reader, method)(*args)
        finally:
            self.requests_made += max(1, self.reader.requests_made - before)

    def active_listings(self):
        return self._read("active_listings")

    def market_data(self, product_id, variant_id):
        return self._read("market_data", product_id, variant_id)

    def listing_payout(self, listing_id):
        return self._read("listing_payout", listing_id)


class PreviewBusy(RuntimeError):
    pass


class IsolatedRepricerPreview:
    def __init__(self, *, scope, reader, repository, sheet, log, allow_test_controls=False):
        if scope != "isolated_test":
            raise ValueError("Repricer controls require isolated_test scope.")
        if any(dependency is None for dependency in (reader, repository, sheet, log)):
            raise ValueError("Supply an isolated reader, repository, Sheet and log.")
        self.reader, self.repository, self.sheet, self.log = reader, repository, sheet, log
        if type(allow_test_controls) is not bool:
            raise ValueError("Test controls require an explicit boolean opt-in.")
        self.allow_test_controls = allow_test_controls
        self._lock = threading.Lock()

    def status(self):
        from sqlalchemy import select
        from services.database_tables import repricer_runs
        from services.repricer_run import DAILY_REQUEST_CAP

        switch = self.log.switch()
        day = datetime.now(timezone.utc).date().isoformat()
        with self.log.engine.connect() as connection:
            rows = connection.execute(select(repricer_runs).order_by(
                repricer_runs.c.started_at.desc(), repricer_runs.c.run_id.desc()).limit(10)).mappings()
            runs = [_run(row) for row in rows]
        return {"scope": "isolated_test", "read_only": True, "controls_enabled": self.allow_test_controls,
                "enabled": switch.enabled, "switch_available": switch.error is None,
                "changed_at": _time(switch.changed_at), "scheduler_running": False,
                "requests_utc_day": day, "requests_today": self.log.requests_on(day),
                "daily_request_cap": DAILY_REQUEST_CAP, "runs": runs}

    def report(self, run_id, after=None):
        from sqlalchemy import func, select
        from services.database_tables import repricer_decisions, repricer_runs

        with self.log.engine.connect() as connection:
            row = connection.execute(select(repricer_runs).where(repricer_runs.c.run_id == run_id)).mappings().first()
            if row is None:
                return None
            condition = repricer_decisions.c.run_id == run_id
            total = connection.scalar(select(func.count()).select_from(repricer_decisions).where(condition))
            statement = select(repricer_decisions).where(condition)
            if after is not None:
                statement = statement.where(repricer_decisions.c.decision_id > after)
            records = connection.execute(statement.order_by(repricer_decisions.c.decision_id).limit(101)).mappings().all()
            products = _current_products(connection, records[:100])
        return {"scope": "isolated_test", "read_only": True, "run": _run(row), "total_decisions": total,
                "decisions": [{**_decision(record), **products.get(record["inventory_id"], {})} for record in records[:100]],
                "next_after": records[99]["decision_id"] if len(records) > 100 else None}

    def set_enabled(self, enabled):
        if not self.allow_test_controls:
            raise PermissionError()
        if not self._lock.acquire(blocking=False):
            raise PreviewBusy()
        try:
            old = self.log.switch()
            if old.error:
                raise RuntimeError("Test switch unavailable.")
            if old.enabled != enabled:
                self.log.set_enabled(enabled, "inventoryiq-isolated-test")
            return {"scope": "isolated_test", "enabled": enabled, "scheduler_running": False}
        finally:
            self._lock.release()

    def decision_run(self, request_id):
        """Log test decisions only. The bot's shadow runner also links/writes Sheets."""
        from services.repricer_log import RunRecord
        from services.repricer_run import DAILY_REQUEST_CAP, REPRICER_REQUEST_BUDGET, decide_listings, sheet_id_counts

        if not self.allow_test_controls:
            raise PermissionError()
        if not self._lock.acquire(blocking=False):
            raise PreviewBusy()
        try:
            # The caller's stable request ID recovers an uncertain HTTP reply without
            # spending the budget again or manufacturing another saved result.
            previous = self.report(request_id)
            if previous is not None:
                return previous
            started = datetime.now(timezone.utc)
            day = started.date().isoformat()
            remaining = DAILY_REQUEST_CAP - self.log.requests_on(day)
            switch = self.log.switch()
            reader = _BudgetReader(self.reader, min(REPRICER_REQUEST_BUDGET, max(0, remaining)))
            status, records = "skipped", []
            note = "Test switch stopped or unavailable; no reads performed."
            if switch.enabled and not switch.error and remaining > 0:
                try:
                    result = decide_listings(reader, self.repository, sheet_id_counts(self.sheet.get_all_values()))
                    records, status, note = result.records(), "completed", "Isolated test decisions only; no links, Sheet cells or prices changed."
                except Exception:
                    status, note = "failed", "Isolated test decision read failed; no links, Sheet cells or prices changed."
            elif remaining <= 0:
                note = "Isolated test daily request budget used; no reads performed."
            self.log.save_run(RunRecord(request_id, "app_test", day, started.isoformat(),
                datetime.now(timezone.utc).isoformat(), status, reader.requests_made, note, mode="shadow"), records)
            return self.report(request_id)
        finally:
            self._lock.release()

    def ghost_run(self, request_id):
        if not self.allow_test_controls:
            raise PermissionError()
        if not self._lock.acquire(blocking=False):
            raise PreviewBusy()
        try:
            from services.repricer_ghost import run_ghost
            run_ghost(request_id, reader=self.reader, repository=self.repository, sheet=self.sheet, log=self.log)
            return self.report(request_id)
        finally:
            self._lock.release()

    def preview(self):
        from services.repricer_run import preview_repricer

        if not self._lock.acquire(blocking=False):
            raise PreviewBusy()
        try:
            result = preview_repricer(reader=self.reader, repository=self.repository,
                                      sheet=self.sheet, log=self.log)
            # Provider errors and decision details can contain sensitive text.
            # Only fixed labels and counts cross this boundary.
            return {
                "scope": "isolated_test", "mode": "shadow", "prices_changed": False,
                "summary": {
                    "decisions": len(result.decisions),
                    "would_lower": sum(item.action == "would_lower" for item in result.decisions),
                    "held": sum(item.action == "hold" for item in result.decisions),
                    "flagged": sum(bool(item.flagged) for item in result.decisions),
                    "market_errors": len(result.market_errors), "payout_errors": len(result.payout_errors),
                    "requests_made": result.requests_made,
                },
            }
        finally:
            self._lock.release()


def register_repricer_controls(app, *, preview=None, business_reports=None):
    if preview is not None and not isinstance(preview, IsolatedRepricerPreview):
        raise ValueError("Supply the explicit isolated repricer preview adapter.")
    if business_reports is not None:
        from mobile_app.repricer_reports import BusinessRepricerReports
        if preview is not None or not isinstance(business_reports, BusinessRepricerReports):
            raise ValueError("Business reports require a separate read-only adapter.")

    def access(*, writing=False, business_only=False):
        now = time.time()
        authenticated_at = session.get("authenticated_at")
        preview_signed_in = (isinstance(authenticated_at, (int, float))
                             and 0 <= now - authenticated_at < 12 * 60 * 60)
        business_signed_in = (bool(session.get("business_user"))
                              and session.get("business_until", 0) > now)
        if not (business_signed_in if business_only else preview_signed_in or business_signed_in):
            return jsonify(error="Sign in to use repricer previews."), 401
        origin = app.extensions.get("business_auth_origin") or request.host_url.rstrip("/")
        supplied = request.headers.get("Origin")
        if (not request.is_secure or request.headers.get("Sec-Fetch-Site") == "cross-site"
                or request.headers.get("X-Scan-Request") != "1"
                or (writing and supplied != origin)
                or (supplied is not None and supplied != origin)):
            return jsonify(error="Open repricer previews from Operations on this server."), 403
        if writing:
            expected = session.get("repricer_preview_csrf")
            supplied_token = request.headers.get("X-CSRF-Token", "")
            if (not isinstance(expected, str)
                    or not hmac.compare_digest(supplied_token.encode("utf-8"), expected.encode("ascii"))):
                return jsonify(error="Reload Operations before previewing."), 403

    @app.get("/api/operations/repricer-preview/config")
    def repricer_preview_config():
        rejected = access(business_only=business_reports is not None)
        if rejected is not None:
            return rejected
        if request.args:
            return jsonify(error="Repricer preview takes no search parameters."), 400
        if preview is None:
            if business_reports is not None:
                return jsonify(enabled=True, scope="business_readonly", mode="saved_reports",
                               controls_enabled=False)
            return jsonify(enabled=False)
        if "repricer_preview_csrf" not in session:
            session["repricer_preview_csrf"] = secrets.token_urlsafe(32)
        return jsonify(enabled=True, scope="isolated_test", mode="shadow",
                       controls_enabled=preview.allow_test_controls,
                       csrf_token=session["repricer_preview_csrf"])

    @app.get("/api/operations/repricer/status")
    def repricer_status():
        rejected = access(business_only=business_reports is not None)
        if rejected is not None:
            return rejected
        reader = business_reports or preview
        if reader is None:
            return jsonify(error="Repricer reports are disabled on this server."), 503
        if request.args:
            return jsonify(error="Status takes no search parameters."), 400
        try:
            return jsonify(**reader.status())
        except Exception:
            return jsonify(error="Stored repricer status is unavailable."), 503

    @app.get("/api/operations/repricer/report/<run_id>")
    def repricer_report(run_id):
        rejected = access(business_only=business_reports is not None)
        if rejected is not None:
            return rejected
        reader = business_reports or preview
        if reader is None:
            return jsonify(error="Repricer reports are disabled on this server."), 503
        after = request.args.get("after")
        if (not _RUN_ID.fullmatch(run_id) or set(request.args) - {"after"}
                or len(request.args.getlist("after")) > 1
                or (after is not None and not _RUN_ID.fullmatch(after))):
            return jsonify(error="Choose a saved run and valid report cursor."), 400
        try:
            report = reader.report(run_id, after)
            if report is None:
                return jsonify(error="Saved run was not found."), 404
            return jsonify(**report)
        except Exception:
            return jsonify(error="Stored repricer report is unavailable."), 503

    @app.post("/api/operations/repricer/<action>")
    def repricer_control(action):
        rejected = access(writing=business_reports is None, business_only=business_reports is not None)
        if rejected is not None:
            return rejected
        if preview is None or not preview.allow_test_controls:
            return jsonify(error="Isolated repricer controls are disabled on this server."), 503
        if (action not in {"start", "stop", "run", "ghost"} or request.args or not request.is_json
                or request.content_length is None or request.content_length > 256):
            return jsonify(error="Choose an isolated test control."), 400
        body = request.get_json(silent=True)
        expected = {"scope", "request_id"} if action in {"run", "ghost"} else {"scope"}
        if (not isinstance(body, dict) or set(body) != expected or body.get("scope") != "isolated_test"
                or (action in {"run", "ghost"} and (not isinstance(body.get("request_id"), str)
                                         or not _RUN_ID.fullmatch(body["request_id"])))):
            return jsonify(error="Only explicit isolated test controls are available."), 400
        try:
            result = (preview.decision_run(body["request_id"]) if action == "run" else
                      preview.ghost_run(body["request_id"]) if action == "ghost" else
                      preview.set_enabled(action == "start"))
            return jsonify(**result)
        except PreviewBusy:
            return jsonify(error="Test repricer is busy. Check its report before retrying."), 409
        except Exception:
            return jsonify(error="Test control could not finish. Check saved reports before retrying."), 503

    @app.post("/api/operations/repricer-preview")
    def repricer_preview_start():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if preview is None:
            return jsonify(error="Repricer previews are disabled on this server."), 503
        if (request.args or not request.is_json or request.content_length is None
                or request.content_length > 256):
            return jsonify(error="Choose an isolated test preview from Operations."), 400
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or body != {"scope": "isolated_test"}:
            return jsonify(error="Only isolated test previews are available."), 400
        try:
            return jsonify(**preview.preview())
        except PreviewBusy:
            return jsonify(error="A preview is already running. Wait before trying again."), 409
        except Exception:
            # No exception text or provider objects in responses or logs.
            return jsonify(error="Preview could not finish. Check saved reports before retrying."), 503
