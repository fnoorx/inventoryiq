"""Attention and routine classification, safe drill-down text and owner review.

Reviewing an Activity item only stamps the existing activity_events.read_at
column. It never deletes, edits or re-sends the event, and it is idempotent.
"""

from collections import Counter
from datetime import datetime, timezone
import re

from sqlalchemy import select, update

from services.database_tables import activity_events


ATTENTION_STATUSES = frozenset({"failed", "needs_review"})
# Quiet outcomes are collapsed behind "Show routine". A warning/error severity
# keeps any event visible, and "started" markers are only progress noise.
QUIET_STATUSES = frozenset({"started", "completed", "succeeded", "skipped"})
JOURNAL_KINDS = ("inventory.edit_journal", "inventory.lifecycle_journal", "repricer.exception_journal", "inventory.sync_resolution_journal", "catalogue.bulk_page")
INVENTORY_ID = re.compile(r"(?<![A-Za-z0-9-])INV-(?:\d{6}|[1-9]\d{6,})(?![A-Za-z0-9])")
MAX_IDS, MAX_LINES, MAX_LINE = 25, 30, 200
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
ORDER_SYNC_KINDS = frozenset({"stockx_orders", "manual.stockx_orders"})
ORDER_SYNC_ISSUE = re.compile(r"(Unmatched order|Order) ([A-Za-z0-9-]{1,40}): .+")
ORDER_SYNC_COUNTS = ("Unmatched orders", "Orders missing data", "Sales pending sheet update")
SHEET_RETRY_ISSUE = "Earlier Sheet updates need review."

NEXT_STEPS = (
    ("repricer", "Open Operations and inspect the original run. Nothing is retried automatically."),
    ("catalogue", "Open Research and check the style code, then request a fresh check if needed."),
    ("sale", "Open the listed items, confirm the sale and Sheet mirror, then retry from the item page."),
    ("manual", "Open the listed items and confirm the saved values before retrying."),
    ("inventory", "Open the listed items and confirm their saved values."),
)


def is_quiet(status, severity):
    return status in QUIET_STATUSES and severity == "info"


def needs_attention(status, read_at):
    return status in ATTENTION_STATUSES and read_at is None


def attention_issue_key(event, action):
    if action and action.get("requires_resolution") and action.get("path"):
        return ("task", action["path"])
    return ("event", *(event.get(field) or "" for field in (
        "kind", "status", "title", "summary", "detail", "action_url")))


def order_sync_issues(event):
    """Return identifiable order issues and whether the run has only those issues."""
    if event["kind"] not in ORDER_SYNC_KINDS or event["status"] != "needs_review":
        return {}, False
    lines = (event.get("detail") or "").splitlines()
    counts = {}
    for line in lines:
        label, _, value = line.partition(": ")
        if label in ORDER_SYNC_COUNTS and value.isascii() and value.isdecimal():
            counts[label] = int(value)
    orders, identified = {}, Counter()
    for line in lines:
        if (match := ORDER_SYNC_ISSUE.fullmatch(line)) and match[2] != "unknown":
            orders[match[2]] = line
            identified[match[1]] += 1
    expected = [identified["Unmatched order"], identified["Order"], 0]
    only_orders = (bool(orders) and [counts.get(label) for label in ORDER_SYNC_COUNTS] == expected
                   and SHEET_RETRY_ISSUE not in lines and not any(line.startswith("+") for line in lines))
    return orders, only_orders


def _next_step(kind, status):
    if status not in ATTENTION_STATUSES:
        return None
    for prefix, text in NEXT_STEPS:
        if kind.startswith(prefix):
            return text
    if status == "failed":
        return "Check Operations for the cause, fix it, then run the job again."
    return "Open the listed items or the linked page, confirm each is correct, then mark reviewed."


def describe_event(row):
    """Add bounded, display-safe drill-down fields to one browse row.

    Only text already stored in the event is used; inventory IDs are matched
    by the permanent INV-###### format, never guessed from other text.
    """
    event = dict(row)
    detail = event.get("detail") or ""
    ids = []
    for text in (event.get("action_url") or "", event.get("summary") or "", detail):
        for match in INVENTORY_ID.findall(text):
            if match not in ids:
                ids.append(match)
    lines = []
    for raw in detail.splitlines():
        line = _CONTROL.sub("", raw).strip()
        if line:
            lines.append(line if len(line) <= MAX_LINE else line[:MAX_LINE - 1] + "…")
    action = event.get("attention_action") or {}
    waiting_feed = (event["kind"] == "feed.scan" and event["status"] == "skipped"
                   and action.get("requires_resolution") and not event.get("read_at"))
    pending_sale = (event["kind"] == "sale.direct" and event["status"] == "completed"
                    and action.get("requires_resolution") and not event.get("read_at"))
    attention = bool((needs_attention(event["status"], event.get("read_at")) or waiting_feed or pending_sale)
                     and not action.get("resolution_verified"))
    event.update(
        inventory_ids=ids[:MAX_IDS], inventory_ids_more=max(0, len(ids) - MAX_IDS),
        detail_lines=lines[:MAX_LINES], detail_lines_more=max(0, len(lines) - MAX_LINES),
        next_step=_next_step(event["kind"], event["status"]),
        routine=is_quiet(event["status"], event["severity"]) and not attention,
        needs_attention=attention,
    )
    return event


class ActivityNotFound(LookupError):
    pass


class ActivityReviewer:
    """The only writer for the owner's reviewed mark."""

    def __init__(self, engine, *, now=lambda: datetime.now(timezone.utc)):
        self.engine, self.now = engine, now

    def mark_reviewed(self, event_id):
        if (type(event_id) is not int or not 1 <= event_id <= 9_223_372_036_854_775_807):
            raise ValueError("Use a valid activity ID.")
        stamp = self.now().astimezone(timezone.utc).isoformat(timespec="milliseconds")
        with self.engine.begin() as connection:
            row = connection.execute(select(
                activity_events.c.kind, activity_events.c.status, activity_events.c.read_at,
            ).where(activity_events.c.id == event_id)).first()
            if row is None or row.kind in JOURNAL_KINDS:
                raise ActivityNotFound("Activity item was not found.")
            if row.status not in ATTENTION_STATUSES:
                raise ValueError("Only failed or needs-review items can be marked reviewed.")
            if row.read_at is not None:
                return {"id": event_id, "reviewed_at": row.read_at, "already_reviewed": True}
            saved = connection.execute(update(activity_events).where(
                activity_events.c.id == event_id, activity_events.c.read_at.is_(None),
            ).values(read_at=stamp).returning(activity_events.c.read_at)).scalar_one_or_none()
            if saved is not None:
                return {"id": event_id, "reviewed_at": saved, "already_reviewed": False}
            # Another device reviewed it between our read and write.
            current = connection.execute(select(activity_events.c.read_at).where(
                activity_events.c.id == event_id)).scalar_one()
            return {"id": event_id, "reviewed_at": current, "already_reviewed": True}
