"""Durable, idempotent app events; producers must supply a stable source key."""

from datetime import datetime, timezone
import re
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from services.database_tables import activity_events


STATUSES = frozenset({"started", "completed", "succeeded", "failed", "skipped", "needs_review"})
SEVERITIES = frozenset({"info", "warning", "error"})
EVENT_FIELDS = ("event_key", "kind", "status", "severity", "title", "summary", "detail", "action_url")


def _required_text(value, name, maximum):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{name} must be nonempty text of at most {maximum} characters.")
    return value.strip()


def _optional_text(value, name, maximum):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > maximum:
        raise ValueError(f"{name} must be text of at most {maximum} characters.")
    return value


def _safe_action_url(value):
    value = _optional_text(value, "action_url", 500)
    if value is None:
        return None
    parsed = urlsplit(value)
    if (not value.startswith("/") or value.startswith("//") or "\\" in value
            or any(ord(character) < 32 for character in value)
            or parsed.scheme or parsed.netloc or parsed.fragment):
        raise ValueError("action_url must be a same-origin app path.")
    return value


def _payload(*, event_key, kind, status, severity, title, summary, detail, action_url):
    event_key = _required_text(event_key, "event_key", 200)
    kind = _required_text(kind, "kind", 64)
    if not re.fullmatch(r"[a-z][a-z0-9_.-]*", kind):
        raise ValueError("kind must be a lowercase event name.")
    if status not in STATUSES or severity not in SEVERITIES:
        raise ValueError("Choose a known event status and severity.")
    return {
        "event_key": event_key,
        "kind": kind,
        "status": status,
        "severity": severity,
        "title": _required_text(title, "title", 160),
        "summary": _required_text(summary, "summary", 500),
        "detail": _optional_text(detail, "detail", 10_000),
        "action_url": _safe_action_url(action_url),
    }


def _same_event(existing, payload):
    if any(existing[name] != payload[name] for name in EVENT_FIELDS):
        raise ValueError("Event key was reused for different activity details.")
    return dict(existing)


def record_activity(connection, *, event_key, kind, status, severity, title, summary,
                    detail=None, action_url=None):
    """Write within the caller's transaction, so a job and its event can commit together."""
    payload = _payload(event_key=event_key, kind=kind, status=status,
                       severity=severity, title=title, summary=summary,
                       detail=detail, action_url=action_url)
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        # sqlite3's legacy mode does not BEGIN for SELECT. Without this, the
        # savepoint INSERT below could survive a caller's later rollback.
        connection.exec_driver_sql("BEGIN")
    existing = connection.execute(select(activity_events).where(
        activity_events.c.event_key == payload["event_key"])).mappings().first()
    if existing is not None:
        return _same_event(existing, payload)

    try:
        with connection.begin_nested():
            connection.execute(activity_events.insert().values(
                **payload, occurred_at=datetime.now(timezone.utc).isoformat(timespec="microseconds"),
            ))
    except IntegrityError:
        # Another writer may have committed this key while we were inserting.
        existing = connection.execute(select(activity_events).where(
            activity_events.c.event_key == payload["event_key"])).mappings().first()
        if existing is None:
            raise
        return _same_event(existing, payload)
    event = dict(connection.execute(select(activity_events).where(
        activity_events.c.event_key == payload["event_key"])).mappings().one())
    # An explicitly installed, engine-local outbox hook participates in this
    # transaction. Its savepoint isolates optional delivery failures from Activity.
    hook = getattr(connection.engine, "_inventoryiq_activity_push", None)
    if hook is not None:
        try:
            with connection.begin_nested():
                hook(connection, event)
        except Exception:
            # No exception text: provider/SQL errors can contain credentials.
            import logging
            logging.getLogger(__name__).warning("Activity push enqueue failed.")
    return event


class ActivityStore:
    def __init__(self, engine):
        self.engine = engine

    def record(self, **event):
        with self.engine.begin() as connection:
            return record_activity(connection, **event)
