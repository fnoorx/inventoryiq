"""Local/test job bridges; no service, credentials, or database is opened here.

Callers must inject callbacks already bound to an isolated database and fake or
copied Sheet. Construction never runs them. This module does not activate a
schedule or authorize production writes. Even shadow repricer runs can write
link/decision/Sheet records, so they require the same isolation.
JobRunStore.finish owns atomic outcome/Activity persistence; adapters only
return safe JobResult summaries and never write separate Activity events.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re
from typing import Callable

from mobile_app.activity_attention import SHEET_RETRY_ISSUE
from mobile_app.job_scheduler import MAX_DETAIL_LENGTH, JobResult


DAILY_STEPS = ("Sheet updates", "New rows", "Sheet edits", "StockX listings")
SHEET_ISSUES = (
    "error", "not_in_sheet", "duplicate_rows", "moved", "overwritten", "missing_columns",
)
BACKFILL_ISSUES = (
    "malformed_ids", "duplicate_ids", "failures", "duplicates_after_write",
    "unplaced_units", "changed_rows", "misplaced_after_write",
)
RECONCILE_ISSUES = (
    "blocked", "blank_text_cells", "unreadable_cells", "pending_skipped", "missing_ids", "malformed_ids",
    "duplicate_ids", "unknown_ids", "missing_from_sheet", "missing_cost_units",
    "different_shoe", "identity_held", "conflicts", "floor_override_column_missing",
)
LINK_ISSUES = (
    "on_unavailable_units", "held", "unmatched", "awaiting_sale_sync",
    "stale_check_failed", "not_in_sheet", "conflicts", "writes_skipped",
)
ROUTINE_HOLD_REASONS = frozenset({"already_lowest", "not_leader", "no_lower_price"})


def _has_issues(result, fields):
    return result is not None and any(bool(getattr(result, name, None)) for name in fields)


def _count(result, field):
    value = getattr(result, field, ())
    if not isinstance(value, (list, tuple, dict)):
        raise ValueError("Job result collection is invalid.")
    return len(value)


def _detail(**counts):
    # Labels are defined only in the mappers below. Never serialize domain
    # objects: they can contain provider response bodies, orders, or secrets.
    return "\n".join(f"{name.replace('_', ' ').capitalize()}: {value}" for name, value in counts.items())


def _text(value, limit=60):
    text = " ".join(str(value or "").split())
    return text[:limit] if text else "unknown"


def _code(value, pattern):
    """Structured identifiers only (order number, style, size, inventory ID)."""
    text = str(value or "").strip()
    return text if re.fullmatch(pattern, text) else "unknown"


ORDER = r"[A-Za-z0-9-]{1,40}"
STYLE = r"[A-Za-z0-9-]{1,30}"
SIZE = r"[A-Za-z0-9./ -]{1,12}"
INVENTORY = r"INV-[0-9]{6,}"
# Reasons can embed provider exception text; show only these fixed phrases.
REASONS = (
    ("no Inventory, Consigned or Pending unit", "no unsold unit of this style and size"),
    ("could not read", "listing read failed; will retry"),
    ("listing has status", "listing status is not sold"),
    ("several of these listings sold", "several matching listings sold"),
    ("holds a different live listing", "every matching unit has another live listing"),
    ("changed during the sync", "unit changed during the sync; will retry"),
)


def _reason(value):
    text = str(value or "")
    for marker, phrase in REASONS:
        if marker in text:
            return phrase
    if re.fullmatch(r"missing [a-zA-Z, ]{1,80}", text):
        return text
    return "needs review"


def _money_text(value):
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return "unknown"
    return f"${amount:.2f}" if amount.is_finite() else "unknown"


def _order_lines(result):
    """One line per sale or problem order, from named, validated fields only.

    Raw order dictionaries (``missing_data[...]['order']``) are never read.
    """
    lines = []
    for item in getattr(result, "unmatched", None) or ():
        item = item if isinstance(item, dict) else {}
        lines.append(f"Unmatched order {_code(item.get('order_number'), ORDER)}: "
                     f"{_code(item.get('style_code'), STYLE)} size {_code(item.get('size'), SIZE)} · "
                     f"{_reason(item.get('reason'))}")
    for item in getattr(result, "missing_data", None) or ():
        item = item if isinstance(item, dict) else {}
        lines.append(f"Order {_code(item.get('order_number'), ORDER)}: {_reason(item.get('reason'))}")
    for update in getattr(result, "updated", None) or ():
        line = (f"Sold {_code(getattr(update, 'inventory_id', ''), INVENTORY)}: "
                f"{_text(getattr(update, 'product_name', '')) if getattr(update, 'product_name', '') else _code(getattr(update, 'style_code', ''), STYLE)} "
                f"size {_code(getattr(update, 'size', ''), SIZE)} · payout {_money_text(getattr(update, 'payout', None))}"
                f" · profit {_money_text(getattr(update, 'profit', None))}")
        lines.append(line)
    return lines


def _with_lines(detail, lines, limit=MAX_DETAIL_LENGTH):
    """Append item lines while the whole detail stays within the saved limit."""
    text = detail
    for index, line in enumerate(lines):
        rest = len(lines) - index - 1
        more = f"\n+{rest} more" if rest else ""
        if len(text) + 1 + len(line) + len(more) > limit:
            return text + f"\n+{len(lines) - index} more"
        text += "\n" + line
    return text


def _sheet_needs_review(result):
    return _has_issues(result, SHEET_ISSUES)


def _links_need_review(result):
    return (_has_issues(result, LINK_ISSUES)
            or _sheet_needs_review(getattr(result, "sheet", None))
            or _sheet_needs_review(getattr(result, "sheet_repair", None)))


def daily_sync_result(result) -> JobResult:
    """Map DailySyncResult without importing its service or exposing row data."""
    if result is None:
        return JobResult("needs_review", summary="Inventory sync returned no result.")
    if getattr(result, "failed_step", None) or getattr(result, "error", None):
        return JobResult("failed", summary="Inventory sync stopped before all steps completed.")
    if (tuple(getattr(result, "completed", ())) != DAILY_STEPS
            or any(getattr(result, name, None) is None for name in (
                "sheet_retry", "backfill", "reconcile_preview", "links"))):
        return JobResult("needs_review", summary="Inventory sync returned an incomplete result.")

    backfill, preview, links = result.backfill, result.reconcile_preview, result.links
    reconcile = getattr(result, "reconcile", None)
    pending_reconcile = bool(preview.changes or preview.blocked or preview.unblocked) and reconcile is None
    review = (
        bool(getattr(result, "reconcile_held", False)) or pending_reconcile
        or (reconcile is not None and not getattr(reconcile, "applied", False))
        or _sheet_needs_review(result.sheet_retry) or _has_issues(backfill, BACKFILL_ISSUES)
        or _has_issues(preview, RECONCILE_ISSUES) or _has_issues(reconcile, RECONCILE_ISSUES)
        or _links_need_review(links)
    )
    counts = dict(
        earlier_sheet_updates=_count(result.sheet_retry, "written"),
        assigned_units=_count(backfill, "assigned"),
        imported_units=_count(backfill, "imported_existing"),
        reconciled_units=_count(reconcile, "applied_ids"),
        linked_listings=_count(links, "linked"),
        removed_stale_links=_count(links, "unlinked_stale"),
        listing_sheet_updates=_count(getattr(links, "sheet", None), "written"),
        listing_sheet_repairs=_count(getattr(links, "sheet_repair", None), "written"),
    )
    summary = ("Inventory sync needs review." if review else
               "Inventory sync completed." if any(counts.values()) else
               "No inventory changes were needed.")
    return JobResult("needs_review" if review else "succeeded", summary=summary, detail=_detail(**counts))


def order_sync_result(result) -> JobResult:
    """Map StockxOrderSyncResult; raw order/customer/provider fields stay private."""
    if result is None or any(not hasattr(result, name) for name in (
            "updated", "already_processed", "missing_data", "unmatched")):
        return JobResult("needs_review", summary="Order sync returned an incomplete result.")
    updated = _count(result, "updated")
    unmatched, missing = _count(result, "unmatched"), _count(result, "missing_data")
    pending = sum(getattr(update, "sheet_written", None) is not True for update in result.updated)
    retry = getattr(result, "sheet_retry", None)
    # A completed service run always records the initial pending-Sheet flush.
    # Without it, even an empty sales list is an incomplete result.
    sheet_issue = retry is None or _sheet_needs_review(retry)
    review = bool(sheet_issue or unmatched or missing or pending)
    summary = ("Order sync needs review." if review else
               "Order sync completed." if updated or _count(retry, "written") else
               "No sales needed recording.")
    detail = _detail(
        recorded_sales=updated, unmatched_orders=unmatched, orders_missing_data=missing,
        sales_pending_sheet_update=pending, already_processed_orders=_count(result, "already_processed"),
        earlier_sheet_updates=_count(retry, "written"),
    )
    if sheet_issue:
        detail += "\n" + SHEET_RETRY_ISSUE
    return JobResult("needs_review" if review else "succeeded", summary=summary,
                     detail=_with_lines(detail, _order_lines(result)))


def repricer_result(result) -> JobResult:
    """Map scheduled shadow results; unexpected live results always need review."""
    if result is None:
        return JobResult("needs_review", summary="Repricer returned no result.")
    if getattr(result, "live_mode", False) or getattr(result, "live_outcomes", ()):
        return JobResult("needs_review", summary="Unexpected live repricer result requires review.")
    status = getattr(result, "status", None)
    if status == "failed":
        return JobResult("failed", summary="Repricer shadow run failed. No price changes were requested.")
    if status == "skipped":
        return JobResult("skipped", summary="Repricer shadow run was skipped.")
    preview = getattr(result, "preview", None)
    if status != "completed" or preview is None:
        return JobResult("needs_review", summary="Repricer returned an incomplete result.")
    decisions = preview.decisions
    checked = _count(preview, "decisions")
    lowering = sum(getattr(decision, "action", None) == "would_lower" for decision in decisions)
    flagged = sum(bool(getattr(decision, "flagged", False)) for decision in decisions)
    market_errors, payout_errors = _count(preview, "market_errors"), _count(preview, "payout_errors")
    unknown = any(getattr(decision, "action", None) not in {"would_lower", "hold"} for decision in decisions)
    held_for_review = sum(
        getattr(decision, "action", None) == "hold"
        and getattr(decision, "reason", None) not in ROUTINE_HOLD_REASONS
        for decision in decisions
    )
    review = bool(
        unknown or held_for_review or flagged or market_errors or payout_errors
        or getattr(result, "link_error", None) or getattr(result, "min_ask_skipped", None)
        or getattr(result, "live_skipped", None) or _links_need_review(getattr(result, "links", None))
        or _sheet_needs_review(getattr(result, "min_ask_sheet", None))
    )
    summary = ("Repricer shadow run needs review. No price changes were requested." if review else
               "Repricer shadow run completed. No prices changed." if lowering else
               "No price changes were suggested by the shadow run.")
    return JobResult("needs_review" if review else "succeeded", summary=summary, detail=_detail(
        listings_checked=checked, suggested_decreases=lowering, flagged_listings=flagged,
        listings_held_for_review=held_for_review,
        market_read_failures=market_errors, payout_read_failures=payout_errors,
    ))


def guarded_live_repricer_result(result) -> JobResult:
    """Summarize an existing scheduled live run without replaying its writes.

    Reuse the ledger Activity classifier so a confirmed price change, an
    unresolved attempt, and a failed preflight cannot be confused with a
    shadow decision. The caller remains responsible for persisting the job
    outcome and for inspecting the original repricer ledger before retrying.
    """
    from services.repricer_activity import repricer_activity_event

    try:
        event = repricer_activity_event(result)
        if not getattr(result, "live_mode", False):
            raise ValueError("Expected a guarded live repricer run.")
        return JobResult(event["status"], summary=event["summary"], detail=event["detail"])
    except (AttributeError, KeyError, TypeError, ValueError):
        # Never include a provider error, result note, or malformed identity
        # in an app-visible outcome.
        return JobResult("needs_review", summary="Live repricer result needs ledger review.")


def activity_digest_result(result) -> JobResult:
    """Summarize record_daily_digest's counts-only dict; nothing else is copied."""
    try:
        day, recorded, queued = result["digest_date"], bool(result["recorded"]), int(result["queued"])
        if not isinstance(day, str) or len(day) != 10:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        return JobResult("needs_review", summary="Activity digest returned an unreadable result.")
    if result.get("event_id") is None:
        return JobResult("skipped", summary=f"No routine updates to summarize for {day}.")
    return JobResult("succeeded", summary=(
        f"Digest for {day} {'recorded' if recorded else 'already recorded'}; {queued} device alerts queued."))


def isolated_job_callbacks(*, scope: str, daily_sync: Callable, order_sync: Callable,
                           shadow_repricer: Callable,
                           activity_digest: Callable | None = None) -> dict[str, Callable[[], JobResult]]:
    """Prepare callbacks only after explicit test-isolation acknowledgement.

    Injection is deliberate: supplying a real service without test-bound
    dependencies is unsafe. This acknowledgement is not a production guard or
    a substitute for binding a fake Sheet and a separate test database.
    """
    if scope != "isolated_test":
        raise ValueError("Job bridges are prepared for isolated_test scope only.")
    if not all(callable(callback) for callback in (daily_sync, order_sync, shadow_repricer)):
        raise ValueError("Supply the three isolated service callbacks.")

    def repricer():
        return repricer_result(shadow_repricer("schedule", live=False))

    return {
        "inventory_daily": lambda: daily_sync_result(daily_sync()),
        "stockx_orders": lambda: order_sync_result(order_sync()),
        "repricer_morning": repricer,
        "repricer_evening": repricer,
        "activity_digest": (lambda: activity_digest_result(activity_digest())) if activity_digest
        else (lambda: JobResult("skipped", summary="No isolated Activity digest was supplied.")),
    }
