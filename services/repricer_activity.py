"""Opt-in test Activity bridge for outcomes of the existing guarded repricer.

This observes an already finished run; it never executes or retries repricing.
There is deliberately no bot hook, environment gate, default DB, migration,
schedule, or push sender here. Production wiring requires a separate review.
Activity's occurrence time is when the bridge records the event; the original
run start and UUID remain in its safe details and stable event key.
"""

from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import re

from services.activity_events import ActivityStore
from services.database_config import DEFAULT_SQLITE_PATH


ROUTINE_HOLDS = frozenset({"already_lowest", "not_leader", "no_lower_price"})
LIVE_STATUSES = frozenset({"confirmed", "held", "failed", "submitted", "uncertain", "prepared"})
SHEET_ISSUES = ("error", "not_in_sheet", "duplicate_rows", "moved", "overwritten", "missing_columns")
LINK_ISSUES = (
    "on_unavailable_units", "held", "unmatched", "awaiting_sale_sync",
    "stale_check_failed", "not_in_sheet", "conflicts", "writes_skipped",
)


def _collection(value):
    if not isinstance(value, (list, tuple)):
        raise ValueError("Invalid repricer result collection.")
    return value


def _issues(result, fields):
    return result is not None and any(bool(getattr(result, field, None)) for field in fields)


def _completed(result, live):
    preview = result.preview
    decisions = _collection(preview.decisions)
    outcomes = _collection(result.live_outcomes)
    lowering = [decision for decision in decisions if decision.action == "would_lower"]
    flagged = sum(bool(decision.flagged) for decision in decisions)
    held = sum(decision.action == "hold" and decision.reason not in ROUTINE_HOLDS
               for decision in decisions)
    market_errors = len(_collection(preview.market_errors))
    payout_errors = len(_collection(preview.payout_errors))
    links = result.links
    link_issue = bool(result.link_error or _issues(links, LINK_ISSUES)
                      or _issues(getattr(links, "sheet", None), SHEET_ISSUES)
                      or _issues(getattr(links, "sheet_repair", None), SHEET_ISSUES))
    sheet_issue = bool(result.min_ask_skipped or _issues(result.min_ask_sheet, SHEET_ISSUES))
    review = bool(flagged or held or market_errors or payout_errors or link_issue or sheet_issue
                  or result.live_skipped
                  or any(decision.action not in {"would_lower", "hold"} for decision in decisions))
    counts = {
        "Listings checked": len(decisions), "Suggested decreases": len(lowering),
        "Flagged listings": flagged, "Decision holds needing review": held,
        "Market read failures": market_errors, "Payout read failures": payout_errors,
        "Linking needs review": int(link_issue), "Min Ask Sheet needs review": int(sheet_issue),
    }
    if live:
        statuses = Counter(outcome.status for outcome in outcomes)
        unknown = sum(count for status, count in statuses.items() if status not in LIVE_STATUSES)
        # A successful summary must cover each proposed decrease exactly once.
        # Listing IDs are used only for this check; never put provider IDs or
        # raw notes in Activity. The original repricer ledger retains them.
        expected = [decision.listing_id for decision in lowering]
        actual = [outcome.listing_id for outcome in outcomes]
        complete = (len(set(expected)) == len(expected) and len(set(actual)) == len(actual)
                    and set(actual) == set(expected))
        pending = statuses["submitted"] + statuses["uncertain"] + statuses["prepared"]
        other_review = bool(review or unknown or not complete or statuses["held"]
                            or statuses["failed"] or result.min_ask_sheet is None)
        review = other_review or bool(pending)
        counts.update({
            "Verified price changes": statuses["confirmed"], "Live preflight holds": statuses["held"],
            "Rejected updates": statuses["failed"], "Unresolved updates": pending,
            "Unknown outcomes": unknown, "Live phase needs review": int(bool(result.live_skipped)),
        })
        if pending and not other_review:
            counts["Price verification only"] = pending
        summary = ("Guarded live repricer needs review. Inspect the original run before retrying."
                   if review else "Guarded live repricer completed; price change outcomes were verified."
                   if statuses["confirmed"] else "Guarded live repricer completed with no price changes.")
    else:
        review = bool(review or outcomes)
        summary = ("Shadow repricer needs review." if review else "Shadow repricer completed."
                   if lowering else "No price changes were suggested by the shadow run.")
        # An inconsistent result must not claim that no changes happened.
        if outcomes:
            summary = "Shadow repricer returned unexpected live outcomes. Review the original run."
        else:
            summary += " No price changes were requested."
    return "needs_review" if review else "succeeded", summary, counts


def repricer_activity_event(result):
    """Pure, allowlisted mapping of an existing RepricerRunResult.

    Identity must be the original internally generated UUID, never a Sheet row,
    listing/order ID, or a new UUID per delivery. Malformed identity is rejected;
    malformed outcome data with valid identity becomes a generic review event.
    No result note, exception, product name, price or provider body is copied.
    """
    run_id = getattr(result, "run_id", None)
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("Supply the original repricer run UUID.")
    trigger = getattr(result, "trigger", None)
    live = getattr(result, "live_mode", None)
    if trigger not in {"manual", "schedule"} or type(live) is not bool or (live and trigger != "schedule"):
        raise ValueError("Invalid repricer trigger or mode.")
    try:
        started = datetime.fromisoformat(result.started_at)
        if started.tzinfo is None or started.utcoffset() is None:
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise ValueError("Supply the original timezone-aware repricer start.") from None
    mode = "live" if live else "shadow"
    status, summary, counts = "needs_review", "Repricer returned an incomplete result. Review the original run.", {}
    try:
        if result.status == "completed":
            status, summary, counts = _completed(result, live)
        elif result.status in {"failed", "skipped"} and not _collection(result.live_outcomes):
            status = result.status
            summary = ("Repricer failed. Review the original run before retrying."
                       if status == "failed" else "Repricer run was skipped.")
    except Exception:
        # Deliberately exclude even the exception type/message from Activity.
        status, summary, counts = "needs_review", "Repricer returned an unreadable result. Review the original run.", {}
    detail = "\n".join([
        f"Run: {run_id}", f"Mode: {mode}", f"Trigger: {trigger}",
        f"Started (UTC): {started.astimezone(timezone.utc).isoformat()}",
        *(f"{label}: {count}" for label, count in counts.items()),
    ])
    return {
        "event_key": f"repricer.run:{run_id}", "kind": "repricer",
        "status": status, "severity": "error" if status == "failed" else "warning" if status == "needs_review" else "info",
        "title": "Guarded live repricer" if live else "Shadow repricer", "summary": summary,
        "detail": detail, "action_url": "/operations",
    }


class IsolatedRepricerActivity:
    """Default-off recording into an existing, explicitly supplied test DB.

    Enabling this bridge does not enable the repricer. Persistence errors and
    conflicting retries are raised to the test caller; a future bot hook must
    isolate them from its pricing and legacy paths and retry *recording* only.
    """

    def __init__(self, engine=None, *, enabled=False, scope=None, test_database_path=None):
        if type(enabled) is not bool:
            raise ValueError("Activity enablement must be an explicit boolean.")
        self._store = None
        if not enabled:
            return
        if scope != "isolated_test" or not test_database_path or engine is None:
            raise ValueError("Supply an isolated_test engine and explicit test database path.")
        path = Path(test_database_path).resolve()
        default = DEFAULT_SQLITE_PATH.resolve()
        is_default = path == default or (path.exists() and default.exists() and path.samefile(default))
        if (engine.dialect.name != "sqlite" or not engine.url.database
                or engine.url.database == ":memory:" or engine.url.query
                or Path(engine.url.database).resolve() != path or is_default or not path.is_file()):
            raise ValueError("Engine must use the existing isolated test database file.")
        self._store = ActivityStore(engine)

    def record_result(self, result):
        if self._store is None:
            return None
        return self._store.record(**repricer_activity_event(result))
