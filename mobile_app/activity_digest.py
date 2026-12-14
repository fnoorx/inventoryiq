"""Optional daily routine digest: one counts-only Activity event per Toronto day.

The digest is itself a routine Activity event, so the existing push outbox
queues it only for active devices whose own routine consent is on (consent is
rechecked at dispatch). Nothing here sends a push, starts a scheduler, or
broadcasts; the job owner must call record_daily_digest explicitly.
"""

from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select

from mobile_app.activity_attention import JOURNAL_KINDS
from services.activity_events import record_activity
from services.database_tables import activity_events

TORONTO = ZoneInfo("America/Toronto")
DIGEST_KIND = "activity.digest"
DIGEST_JOB_KIND = "activity_digest"  # the scheduled job's own outcome event
DIGEST_STATUSES = ("succeeded", "completed", "skipped")
MAX_KINDS, MAX_ROWS = 8, 10_000


def previous_toronto_day(now):
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Use a timezone-aware time.")
    return now.astimezone(TORONTO).date() - timedelta(days=1)


def toronto_day_bounds(day):
    """UTC [start, end) of one Toronto calendar day, correct across DST changes."""
    if not isinstance(day, date) or isinstance(day, datetime):
        raise ValueError("Use a calendar date.")
    start = datetime.combine(day, time.min, TORONTO)
    end = datetime.combine(day + timedelta(days=1), time.min, TORONTO)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def _when(value):
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo is not None and moment.utcoffset() is not None else None


def build_daily_digest(events, *, digest_date):
    """Pure: summarize routine events of one Toronto day, or None if there were none.

    Only statuses, kinds and counts are used. Titles, summaries, details and
    IDs are never copied, so the record is safe for a generic lock-screen alert.
    """
    start, end = toronto_day_bounds(digest_date)
    statuses, kinds = Counter(), Counter()
    for event in events:
        when = _when(event.get("occurred_at"))
        if (event.get("status") not in DIGEST_STATUSES or event.get("severity") != "info"
                or event.get("kind") in JOURNAL_KINDS or str(event.get("kind", "")).startswith(DIGEST_KIND)
                or event.get("kind") == DIGEST_JOB_KIND
                or when is None or not start <= when.astimezone(timezone.utc) < end):
            continue
        statuses[event["status"]] += 1
        kinds[event["kind"]] += 1
    total = sum(statuses.values())
    if total == 0:
        return None
    shown = kinds.most_common(MAX_KINDS)
    other = total - sum(count for _, count in shown)
    parts = [f"{statuses[name]} {name}" for name in DIGEST_STATUSES if statuses[name]]
    day = digest_date.isoformat()
    detail = "\n".join([f"Day (Toronto): {day}", f"Routine updates: {total}",
                        *(f"{name}: {statuses[name]}" for name in DIGEST_STATUSES if statuses[name]),
                        *(f"{kind}: {count}" for kind, count in sorted(shown)),
                        *([f"other kinds: {other}"] if other else [])])
    return {
        "event_key": f"{DIGEST_KIND}:{day}", "kind": DIGEST_KIND, "status": "completed",
        "severity": "info", "title": "Daily routine summary",
        "summary": f"{total} routine update{'s' if total != 1 else ''} on {day}: {', '.join(parts)}.",
        "detail": detail, "action_url": "/activity",
    }


def record_daily_digest(engine, *, owner, now=None, routine_enabled=False,
                        approved_subscription_ids=None):
    """Record yesterday's digest once and queue it for routine-consented devices.

    Idempotent per Toronto day: a repeat never re-reads late events into a
    different record, and the outbox ignores devices already queued. With
    routine_enabled False (the default) the digest is recorded but nothing is
    queued. Returns safe counts only.
    """
    from mobile_app.push_delivery import enqueue_activity_push

    moment = now if now is not None else datetime.now(timezone.utc)
    day = previous_toronto_day(moment)
    start, end = toronto_day_bounds(day)
    key = f"{DIGEST_KIND}:{day.isoformat()}"
    with engine.begin() as connection:
        existing = connection.execute(select(activity_events.c.id).where(
            activity_events.c.event_key == key)).scalar_one_or_none()
        if existing is None:
            rows = connection.execute(select(
                activity_events.c.kind, activity_events.c.status, activity_events.c.severity,
                activity_events.c.occurred_at,
            ).where(
                activity_events.c.status.in_(DIGEST_STATUSES),
                # Stored times are fixed-format UTC strings, so this prefilter is
                # lexicographic; the pure builder rechecks each parsed time.
                activity_events.c.occurred_at >= (start - timedelta(hours=1)).isoformat(timespec="milliseconds"),
                activity_events.c.occurred_at < (end + timedelta(hours=1)).isoformat(timespec="milliseconds"),
            ).limit(MAX_ROWS)).mappings().all()
            digest = build_daily_digest(rows, digest_date=day)
            if digest is None:
                return {"digest_date": day.isoformat(), "event_id": None, "recorded": False, "queued": 0}
            event_id = record_activity(connection, **digest)["id"]
        else:
            event_id = existing
        queued = enqueue_activity_push(
            connection, event_id=event_id, owner=owner, now=moment,
            routine_enabled=routine_enabled, approved_subscription_ids=approved_subscription_ids)
    return {"digest_date": day.isoformat(), "event_id": event_id,
            "recorded": existing is None, "queued": queued}
