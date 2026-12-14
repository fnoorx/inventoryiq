"""Explicit, owner-bound Web Push outbox; no worker or network calls at import.

Activity remains the record of truth. Failed/needs-review outcomes alert
subscribed devices. Routine outcomes require an additional explicit per-device
preference; subscription alone currently consents only to actionable alerts.
Call enqueue_activity_push in the event producer's transaction. There is no
inferred audience, historical backfill, or automatic dispatch.
"""

from datetime import datetime, timedelta, timezone
import hashlib
import json

from sqlalchemy import select, update

from mobile_app.push_subscriptions import _owner, category_overrides
from mobile_app.web_push import validate_endpoint
from mobile_app.notification_policy import device_alert_enabled, is_routine, notification_code
from services.database_tables import activity_events, push_deliveries, push_subscriptions


ACTIONABLE_STATUSES = frozenset({"failed", "needs_review"})
ROUTINE_STATUSES = frozenset({"completed", "succeeded", "skipped"})
MAX_ATTEMPTS = 4


def _utc(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Delivery times must be timezone-aware.")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _subscription_version(row):
    # Rotation at the same clock tick must also invalidate the queued attempt.
    values = [row[name] for name in ("owner", "endpoint", "p256dh", "auth", "updated_at")]
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def _device_allows(subscription, code):
    try:
        return device_alert_enabled(code, subscription["routine_enabled"],
                                    category_overrides(subscription["category_preferences"]))
    except ValueError:
        return False


def enqueue_activity_push(connection, *, event_id, owner, now=None,
                          routine_enabled=False, approved_subscription_ids=None):
    """Atomically persist one intent per existing event and consenting device.

    The caller authorizes the target owner; the business-wide Activity table
    cannot determine recipients. Never accept the owner from an HTTP payload.
    Idempotency is permanent even if a subscription is later reactivated.
    """
    owner = _owner(owner)
    if type(routine_enabled) is not bool:
        raise ValueError("Routine alert enablement must be an explicit boolean.")
    if type(event_id) is not int or event_id < 1:
        raise ValueError("Use a persisted Activity event ID.")
    timestamp = _utc(now if now is not None else datetime.now(timezone.utc))
    event = connection.execute(select(activity_events).where(
        activity_events.c.id == event_id)).mappings().first()
    if event is None:
        raise ValueError("Activity event does not exist.")
    code = notification_code(event)
    if code is None:
        return 0
    routine = is_routine(code)
    if routine and not routine_enabled:
        return 0
    if connection.dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    elif connection.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        raise ValueError("Push delivery requires SQLite or PostgreSQL.")
    subscriptions = connection.execute(select(push_subscriptions).where(
        push_subscriptions.c.owner == owner, push_subscriptions.c.active.is_(True))
        .order_by(push_subscriptions.c.id).with_for_update()).mappings().all()
    added = 0
    for subscription in subscriptions:
        if (approved_subscription_ids is not None
                and subscription["id"] not in approved_subscription_ids):
            continue
        if not _device_allows(subscription, code):
            continue
        # New registrations never receive old Activity. Parse aware timestamps
        # instead of comparing mixed precision/offset ISO strings.
        try:
            registered = max(datetime.fromisoformat(subscription["created_at"]),
                             datetime.fromisoformat(subscription["updated_at"]))
            occurred = datetime.fromisoformat(event["occurred_at"])
            if registered.tzinfo is None or occurred.tzinfo is None or registered > occurred:
                continue
        except (ValueError, TypeError):
            continue
        if code in {"sync", "repricer", "job", "scan_issue"}:
            # One unchanged issue per hour/device. A different outcome in
            # between starts a new incident; new sales are never suppressed.
            latest = connection.execute(select(activity_events).where(
                activity_events.c.kind == event["kind"], activity_events.c.id != event_id,
                activity_events.c.status.in_(ACTIONABLE_STATUSES | ROUTINE_STATUSES))
                .order_by(activity_events.c.occurred_at.desc(), activity_events.c.id.desc())
                .limit(1)).mappings().first()
            if (latest is not None and latest["status"] in ROUTINE_STATUSES
                    and datetime.fromisoformat(latest["occurred_at"]) > occurred):
                continue  # A newer recovery already superseded this failure.
            previous = connection.execute(select(activity_events, push_deliveries.c.created_at.label("queued_at"))
                .join(push_deliveries, push_deliveries.c.event_id == activity_events.c.id)
                .where(push_deliveries.c.subscription_id == subscription["id"],
                       push_deliveries.c.owner == owner, activity_events.c.kind == event["kind"],
                       activity_events.c.id != event_id)
                .order_by(push_deliveries.c.created_at.desc(), activity_events.c.id.desc()).limit(1)).mappings().first()
            if previous is not None:
                unchanged = all(previous[key] == event[key] for key in ("status", "severity", "title", "summary", "detail"))
                elapsed = occurred - datetime.fromisoformat(previous["occurred_at"])
                same_latest = latest is not None and all(latest[key] == event[key] for key in ("status", "severity", "title", "summary", "detail"))
                if same_latest and unchanged and abs(elapsed) < timedelta(hours=1):
                    continue
        inserted = connection.execute(insert(push_deliveries).values(
            event_id=event_id, subscription_id=subscription["id"], owner=owner,
            subscription_version=_subscription_version(subscription), state="pending", attempts=0,
            available_at=timestamp, created_at=timestamp, updated_at=timestamp,
        ).on_conflict_do_nothing(index_elements=[push_deliveries.c.event_id,
                                               push_deliveries.c.subscription_id])
          .returning(push_deliveries.c.event_id)).scalar_one_or_none()
        added += int(inserted is not None)
    return added


class PushDeliveryStore:
    """One explicit recipient and sender; construction never migrates a DB.

    Claims commit before transport. A crash leaves 'sending', which recovery
    marks 'unknown' only after confirming the former dispatcher stopped. Neither
    unknown nor accepted is resent. Only an explicit HTTP 429 rejection retries
    (bounded exponential backoff); transport errors and 5xx are ambiguous.
    A provider acceptance is not confirmation of display on the device.
    """

    def __init__(self, engine, *, owner, sender, enabled=False,
                 routine_enabled=False, approved_endpoints=None,
                 now=lambda: datetime.now(timezone.utc)):
        if type(enabled) is not bool:
            raise ValueError("Push dispatch enablement must be an explicit boolean.")
        if type(routine_enabled) is not bool:
            raise ValueError("Routine alert enablement must be an explicit boolean.")
        self.engine, self.owner, self.sender = engine, _owner(owner), sender
        self.routine_enabled = routine_enabled
        if approved_endpoints is not None:
            if (not isinstance(approved_endpoints, frozenset)
                    or not approved_endpoints):
                raise ValueError("Supply a nonempty reviewed set of push device endpoints.")
            self.approved_subscription_ids = frozenset(
                hashlib.sha256(validate_endpoint(endpoint).encode()).hexdigest()
                for endpoint in approved_endpoints)
        else:
            self.approved_subscription_ids = None
        self.enabled, self.now = enabled, now

    def enqueue(self, event_id):
        with self.engine.begin() as connection:
            return enqueue_activity_push(connection, event_id=event_id, owner=self.owner,
                                         now=self.now(), routine_enabled=self.routine_enabled,
                                         approved_subscription_ids=self.approved_subscription_ids)

    def dispatch_one(self, *, event_id=None, subscription_id=None):
        """Attempt at most one due delivery, returning a safe status only."""
        if (event_id is None) != (subscription_id is None):
            raise ValueError("Select both the Activity event and device for explicit delivery.")
        if event_id is not None and (type(event_id) is not int or event_id < 1
                or not isinstance(subscription_id, str) or len(subscription_id) != 64):
            raise ValueError("Select a valid Activity event and device for explicit delivery.")
        if not self.enabled:
            return "disabled"
        timestamp = _utc(self.now())
        selected = () if event_id is None else (
            push_deliveries.c.event_id == event_id,
            push_deliveries.c.subscription_id == subscription_id,
        )
        with self.engine.begin() as connection:
            row = connection.execute(select(push_deliveries).where(
                *selected,
                push_deliveries.c.owner == self.owner,
                push_deliveries.c.state.in_(("pending", "retry")),
                push_deliveries.c.available_at <= timestamp,
            ).order_by(push_deliveries.c.available_at, push_deliveries.c.event_id,
                       push_deliveries.c.subscription_id).limit(1).with_for_update(skip_locked=True)
            ).mappings().first()
            if row is None:
                return "idle"
            identity = (push_deliveries.c.event_id == row["event_id"],
                        push_deliveries.c.subscription_id == row["subscription_id"],
                        push_deliveries.c.owner == self.owner)
            subscription = connection.execute(select(push_subscriptions).where(
                push_subscriptions.c.id == row["subscription_id"],
                push_subscriptions.c.owner == self.owner)).mappings().first()
            event = connection.execute(select(activity_events).where(
                activity_events.c.id == row["event_id"])).mappings().first()
            code = notification_code(event) if event is not None else None
            if (subscription is None or not subscription["active"]
                    or (self.approved_subscription_ids is not None
                        and row["subscription_id"] not in self.approved_subscription_ids)
                    or _subscription_version(subscription) != row["subscription_version"]
                    or code is None
                    or (is_routine(code) and not self.routine_enabled)
                    or not _device_allows(subscription, code)):
                connection.execute(update(push_deliveries).where(*identity,
                    push_deliveries.c.state == row["state"]).values(state="cancelled", updated_at=timestamp))
                return "cancelled"
            claimed = connection.execute(update(push_deliveries).where(*identity,
                push_deliveries.c.state == row["state"], push_deliveries.c.attempts == row["attempts"]
            ).values(state="sending", attempts=row["attempts"] + 1, updated_at=timestamp))
            if claimed.rowcount != 1:
                return "idle"
        # Do not hold a transaction across a provider call. A concurrent revoke
        # can stop future claims, but cannot recall an already claimed request.
        try:
            target = {"endpoint": subscription["endpoint"], "keys": {
                "p256dh": subscription["p256dh"], "auth": subscription["auth"]}}
            if callable(getattr(self.sender, "send_notification", None)):
                result = self.sender.send_notification(target, code=code, event_id=row["event_id"])
            else:
                result = self.sender.send_action(target)
            status, code = result.status, result.status_code
        except Exception:
            # Exceptions may contain endpoint capabilities or provider bodies.
            status, code = "unknown", None
        if type(code) is not int or not 100 <= code <= 599:
            code = None
        if status == "accepted" and code is not None and 200 <= code < 300:
            state = "accepted"
        elif status == "expired" and code in {404, 410}:
            state = "expired"
        elif status == "disabled":
            # No call occurred, but require explicit operator intervention to
            # resolve mismatched sender configuration instead of busy retrying.
            state = "failed"
        elif status == "failed" and code == 429:
            state = "retry" if row["attempts"] + 1 < MAX_ATTEMPTS else "failed"
        elif status == "failed" and code is not None and 400 <= code < 500 and code != 408:
            state = "failed"
        else:
            state = "unknown"
        finished = self.now()
        values = dict(state=state, status_code=code, updated_at=_utc(finished))
        if state == "retry":
            values["available_at"] = _utc(finished + timedelta(seconds=60 * 2 ** row["attempts"]))
        with self.engine.begin() as connection:
            saved = connection.execute(update(push_deliveries).where(*identity,
                push_deliveries.c.state == "sending", push_deliveries.c.attempts == row["attempts"] + 1
            ).values(**values))
            if saved.rowcount != 1:
                return "unknown"
            if state == "expired":
                # Do not disable a replacement key/consent registered mid-send.
                connection.execute(update(push_subscriptions).where(
                    push_subscriptions.c.id == subscription["id"],
                    push_subscriptions.c.owner == self.owner,
                    push_subscriptions.c.updated_at == subscription["updated_at"],
                    push_subscriptions.c.p256dh == subscription["p256dh"],
                    push_subscriptions.c.auth == subscription["auth"],
                    push_subscriptions.c.active.is_(True),
                ).values(active=False, updated_at=_utc(finished)))
        return state

    def mark_interrupted_unknown(self, *, dispatcher_stopped):
        """Reconcile crash claims without replaying a potentially accepted push."""
        if dispatcher_stopped is not True:
            raise ValueError("Confirm the former dispatcher stopped before recovery.")
        with self.engine.begin() as connection:
            return connection.execute(update(push_deliveries).where(
                push_deliveries.c.owner == self.owner, push_deliveries.c.state == "sending"
            ).values(state="unknown", updated_at=_utc(self.now()))).rowcount
