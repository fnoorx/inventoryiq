"""Isolated, opt-in request/result bridge to start one local FEED scan.

The signed-in owner asks the app to start the home-PC scraper. The request is
a short-lived message: the PC must acknowledge it within the expiry or the scan
is "not_started" for good. A request the PC picks up late is refused by the
worker, never run, and a late acknowledgement is a review item, never revived.
Scan state and outcomes live in the Activity store so a restart or another
device sees them. No production queue, AWS client or factory is configured
here; callers inject every dependency. Chrome viewing is out of scope.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
import threading
from uuid import UUID

from sqlalchemy import select

from mobile_app.catalogue_bridge import queue_urls
from services.activity_events import ActivityStore
from services.database_tables import activity_events


VERSION = 1
KIND = "feed.scan"
MAX_BODY_BYTES = 2048
EXPIRY_SECONDS = 30        # the PC must acknowledge a request within this time
ACK_GRACE_SECONDS = 15     # app-side polling slack; the PC still refuses after EXPIRY_SECONDS
RUN_SECONDS = 3600         # an acknowledged scan with no outcome by then is failed
MAX_PAGES = 1000
MAX_PRODUCTS = 20_000      # same bound as mobile_app.feed_sync
FAILURE_REASONS = frozenset({"scrape_failed", "publish_failed", "incomplete"})
RESULT_BASE = ("version", "request_id", "event", "sent_at")
RESULT_FIELDS = {
    "started": (),
    "progress": ("pages", "products"),
    "completed": ("products", "new", "price_changes", "published_version"),
    "failed": ("reason",),
}
# Optional extra fields. Progress may add a total only when the scraper truly knows it.
OPTIONAL_FIELDS = {"progress": ("total",)}
_VERSION_ID = re.compile(r"[a-f0-9]{32}\Z")


class FeedTriggerError(RuntimeError):
    pass


class FeedScanBusy(FeedTriggerError):
    """Another scan is pending or running; ``scan`` is its current view."""

    def __init__(self, scan):
        super().__init__("A FEED scan is already running. Wait for it to finish.")
        self.scan = scan


def _now(value=None):
    value = value or datetime.now(timezone.utc)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("FEED scan messages need an aware timestamp.")
    return value.astimezone(timezone.utc)


def _date(value):
    if not isinstance(value, str):
        raise ValueError("Invalid FEED scan timestamp.")
    try:
        return _now(datetime.fromisoformat(value))
    except ValueError:
        raise ValueError("Invalid FEED scan timestamp.") from None


def _uuid(value):
    try:
        parsed = UUID(value)
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Use an app request UUID.") from None
    if not isinstance(value, str) or parsed.version != 4 or parsed.hex != value:
        raise ValueError("Use an app request UUID.")
    return value


def _count(value, maximum):
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError("FEED scan count is out of range.")
    return value


def encode(value):
    try:
        body = json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        if len(body.encode("utf-8")) > MAX_BODY_BYTES:
            raise ValueError
        return body
    except (TypeError, ValueError):
        raise ValueError("FEED scan message is invalid or oversized.") from None


def _body(value, fields):
    try:
        if isinstance(value, str):
            if len(value.encode("utf-8")) > MAX_BODY_BYTES:
                raise ValueError
            value = json.loads(value, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        if (not isinstance(value, dict) or set(value) != set(fields)
                or type(value.get("version")) is not int or value["version"] != VERSION):
            raise ValueError
        encode(value)
        return value
    except (TypeError, ValueError, KeyError):
        raise ValueError("FEED scan message has an unsupported schema.") from None


# --- app -> PC request -------------------------------------------------------

def request_message(request_id, *, now=None):
    now = _now(now)
    return {"version": VERSION, "request_id": _uuid(request_id), "created_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=EXPIRY_SECONDS)).isoformat()}


def parse_request(body, *, now=None, allow_expired=False):
    """Validate a request. The worker never passes allow_expired."""
    now = _now(now)
    value = _body(body, ("version", "request_id", "created_at", "expires_at"))
    created, expires = _date(value["created_at"]), _date(value["expires_at"])
    if (_uuid(value["request_id"]) != value["request_id"]
            or expires - created != timedelta(seconds=EXPIRY_SECONDS)
            or created > now + timedelta(seconds=5) or (expires <= now and not allow_expired)):
        raise ValueError("FEED scan request identity or deadline is invalid.")
    return value


# --- PC -> app result messages ----------------------------------------------

def result_message(request, event, *, now=None, **fields):
    now = _now(now)
    request = parse_request(request, now=now, allow_expired=True)
    required = set(RESULT_FIELDS.get(event, ()))
    if event not in RESULT_FIELDS or not required <= set(fields) or not set(fields) <= required | set(
            OPTIONAL_FIELDS.get(event, ())):
        raise ValueError("FEED scan result fields are invalid.")
    message = {"version": VERSION, "request_id": request["request_id"], "event": event,
               "sent_at": now.isoformat(), **fields}
    return parse_result(message, expected_request=request, now=now)


def _load(value):
    if isinstance(value, str):
        if len(value.encode("utf-8")) > MAX_BODY_BYTES:
            raise ValueError("FEED scan message has an unsupported schema.")
        try:
            return json.loads(value, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        except ValueError:
            raise ValueError("FEED scan message has an unsupported schema.") from None
    return value


def parse_result(body, *, expected_request, now=None):
    now = _now(now)
    raw = _load(body)
    event = raw.get("event") if isinstance(raw, dict) else None
    if event not in RESULT_FIELDS:
        raise ValueError("FEED scan result event is invalid.")
    optional = tuple(name for name in OPTIONAL_FIELDS.get(event, ()) if name in raw)
    value = _body(raw, RESULT_BASE + RESULT_FIELDS[event] + optional)
    request = parse_request(expected_request, now=now, allow_expired=True)
    if value["request_id"] != request["request_id"]:
        raise ValueError("FEED scan result does not match its request.")
    sent = _date(value["sent_at"])
    if sent < _date(request["created_at"]) - timedelta(seconds=5) or sent > now + timedelta(seconds=5):
        raise ValueError("FEED scan result timestamp is invalid.")
    if event == "started" and sent > _date(request["expires_at"]):
        raise ValueError("FEED scan acknowledgement arrived after the request expired.")
    if event == "progress":
        _count(value["pages"], MAX_PAGES)
        products = _count(value["products"], MAX_PRODUCTS)
        if "total" in value and _count(value["total"], MAX_PRODUCTS) < max(products, 1):
            raise ValueError("FEED scan progress total is inconsistent.")
    elif event == "completed":
        total = _count(value["products"], MAX_PRODUCTS)
        if _count(value["new"], MAX_PRODUCTS) > total or _count(value["price_changes"], MAX_PRODUCTS) > total:
            raise ValueError("FEED scan counts are inconsistent.")
        if not isinstance(value["published_version"], str) or not _VERSION_ID.match(value["published_version"]):
            raise ValueError("FEED scan publication version is invalid.")
    elif event == "failed" and value["reason"] not in FAILURE_REASONS:
        raise ValueError("FEED scan failure reason is invalid.")
    return value


# --- app side ----------------------------------------------------------------

_SUFFIXES = ("requested", "ack", "not_started", "result", "failed", "timeout",
             "invalid_result", "conflict", "late_message")


class FeedScanBridge:
    """App owner. Inject a queue client and an Activity-capable engine."""

    def __init__(self, *, engine, client, request_url, result_url, now=None):
        self.request_url, self.result_url = queue_urls(request_url, result_url)
        self.engine, self.client = engine, client
        self.activity = ActivityStore(engine)
        self.now = now or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()
        self._progress = {}

    # -- persistence helpers
    def _saved(self, request_id):
        prefix = f"feed:{request_id}:"
        with self.engine.connect() as connection:
            rows = connection.execute(select(activity_events.c.event_key, activity_events.c.detail).where(
                activity_events.c.event_key.in_([prefix + name for name in _SUFFIXES]))).all()
        return {key[len(prefix):]: (json.loads(detail) if detail else {}) for key, detail in rows}

    def _latest_request_id(self):
        with self.engine.connect() as connection:
            key = connection.execute(select(activity_events.c.event_key).where(
                activity_events.c.kind == KIND, activity_events.c.event_key.like("feed:%:requested"),
            ).order_by(activity_events.c.id.desc()).limit(1)).scalar_one_or_none()
        return key[len("feed:"):-len(":requested")] if key else None

    def _derive(self, saved, now):
        """Return (status, reason) from saved events and the clock alone."""
        request = saved["requested"]["request"]
        expires = _date(request["expires_at"])
        if any(name in saved for name in ("conflict", "invalid_result", "late_message")):
            return "needs_review", None
        if "result" in saved:
            return "completed", None
        if "failed" in saved:
            return "failed", saved["failed"].get("reason")
        if "timeout" in saved:
            return "failed", "timeout"
        if "not_started" in saved:
            return "not_started", saved["not_started"].get("reason", "no_acknowledgement")
        if "ack" in saved:
            if now > _date(saved["ack"]["received_at"]) + timedelta(seconds=RUN_SECONDS):
                return "failed", "timeout"
            return "started", None
        if now > expires + timedelta(seconds=ACK_GRACE_SECONDS):
            return "not_started", "no_acknowledgement"
        return "pending", None

    def _view(self, request_id, saved, now):
        status, reason = self._derive(saved, now)
        view = {"request_id": request_id, "status": status, "reason": reason,
                "created_at": saved["requested"]["request"]["created_at"],
                "progress": None, "summary": None}
        if status == "started":
            view["progress"] = self._progress.get(request_id)
        if status == "completed":
            view["summary"] = {key: saved["result"][key] for key in
                               ("products", "new", "price_changes", "finished_at")}
        return view

    def _record(self, request_id, suffix, *, status, severity, title, summary, detail=None):
        self.activity.record(event_key=f"feed:{request_id}:{suffix}", kind=KIND, status=status,
                             severity=severity, title=title, summary=summary,
                             detail=encode(detail) if detail is not None else None,
                             action_url="/activity" if suffix != "requested" else "/research")

    def _settle(self, request_id, saved, now):
        """Persist a time-based outcome (not started / timeout) once."""
        status, reason = self._derive(saved, now)
        if status == "not_started" and "not_started" not in saved:
            self._record(request_id, "not_started", status="skipped", severity="warning",
                         title="FEED scan not started",
                         summary="The home PC did not acknowledge the request in time. It will not run later; retry when the PC is on.",
                         detail={"reason": reason})
        elif status == "failed" and reason == "timeout" and "timeout" not in saved:
            self._record(request_id, "timeout", status="failed", severity="error",
                         title="FEED scan did not finish",
                         summary="The home PC started a scan but reported no outcome in time. Check the PC before retrying.")
        else:
            return saved
        return self._saved(request_id)

    # -- owner-facing API
    def start(self, *, owner, request_id):
        if not isinstance(owner, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", owner):
            raise ValueError("Use an authenticated app owner.")
        _uuid(request_id)
        with self._lock:
            now = _now(self.now())
            saved = self._saved(request_id)
            if "requested" in saved:
                if saved["requested"]["owner"] != owner:
                    raise ValueError("FEED scan request ID was reused.")
                return self._view(request_id, saved, now)
            latest = self._latest_request_id()
            if latest is not None:
                other = self._saved(latest)
                if "requested" in other and self._derive(other, now)[0] in {"pending", "started"}:
                    raise FeedScanBusy(self._view(latest, other, now))
            request = request_message(request_id, now=now)
            self._record(request_id, "requested", status="started", severity="info",
                         title="FEED scan requested", summary="Asking the home PC to run The FEED scan.",
                         detail={"owner": owner, "request": request})
            try:
                self.client.send_message(QueueUrl=self.request_url, MessageBody=encode(request))
            except Exception:
                self._record(request_id, "not_started", status="skipped", severity="warning",
                             title="FEED scan not started",
                             summary="The scan request could not be queued. Retry later.",
                             detail={"reason": "queue_failed"})
                raise FeedTriggerError("The FEED scan could not be queued. Retry later.") from None
            return self._view(request_id, self._saved(request_id), now)

    def status(self, *, owner):
        """Read-only: the owner's latest scan plus the last completed result."""
        if not isinstance(owner, str) or not owner:
            raise ValueError("Use an authenticated app owner.")
        now = _now(self.now())
        scan = None
        latest = self._latest_request_id()
        if latest is not None:
            saved = self._saved(latest)
            if "requested" in saved and saved["requested"].get("owner") == owner:
                scan = self._view(latest, saved, now)
        with self.engine.connect() as connection:
            row = connection.execute(select(activity_events.c.detail).where(
                activity_events.c.kind == KIND, activity_events.c.status == "completed",
                activity_events.c.event_key.like("feed:%:result"),
            ).order_by(activity_events.c.id.desc()).limit(1)).scalar_one_or_none()
        last = None
        if row:
            saved_result = json.loads(row)
            last = {key: saved_result[key] for key in
                    ("request_id", "products", "new", "price_changes", "finished_at", "published_version")}
        return {"enabled": True, "scan": scan, "last_completed": last}

    def sweep(self):
        """Persist not-started/timeout outcomes for the latest scan. DB only."""
        with self._lock:
            latest = self._latest_request_id()
            if latest is None:
                return {"settled": 0}
            saved = self._saved(latest)
            if "requested" not in saved:
                return {"settled": 0}
            return {"settled": int(self._settle(latest, saved, _now(self.now())) is not saved)}

    # -- result queue
    def poll_once(self):
        try:
            messages = self.client.receive_message(QueueUrl=self.result_url, MaxNumberOfMessages=1,
                                                   WaitTimeSeconds=20, VisibilityTimeout=30).get("Messages", [])
            if not messages:
                return "idle"
            message = messages[0]
            receipt = message["ReceiptHandle"]
            if not isinstance(receipt, str) or not receipt:
                raise ValueError
        except Exception:
            raise FeedTriggerError("FEED scan result queue could not be read.") from None
        outcome = self._handle(message.get("Body"))
        self._delete(receipt)
        return outcome

    def _handle(self, raw):
        with self._lock:
            now = _now(self.now())
            request_id = None
            try:
                value = json.loads(raw, parse_constant=lambda _: (_ for _ in ()).throw(ValueError())) \
                    if isinstance(raw, str) and len(raw.encode("utf-8")) <= MAX_BODY_BYTES else raw
                if isinstance(value, dict):
                    request_id = _uuid(value.get("request_id"))
            except (ValueError, TypeError):
                return "discarded"
            saved = self._saved(request_id) if request_id else {}
            if "requested" not in saved:
                return "discarded"  # unknown or unrelated request ID
            request = saved["requested"]["request"]
            try:
                message = parse_result(value, expected_request=request, now=now)
            except (ValueError, TypeError, KeyError):
                self._review(request_id, "invalid_result", "A worker reply did not match its saved scan request.")
                return "needs_review"
            return self._apply(request_id, saved, message, now)

    def _review(self, request_id, suffix, summary):
        self._record(request_id, suffix, status="needs_review", severity="warning",
                     title="FEED scan needs review", summary=summary + " Review the PC before retrying.")

    def _apply(self, request_id, saved, message, now):
        event = message["event"]
        saved = self._settle(request_id, saved, now)  # a missed deadline wins before any new message
        status, _ = self._derive(saved, now)
        if status == "pending":
            # In time. SQS standard queues can reorder, so an early progress or outcome also acknowledges.
            self._record(request_id, "ack", status="started", severity="info",
                         title="FEED scan started", summary="The home PC is running The FEED scan.",
                         detail={"sent_at": message["sent_at"], "received_at": now.isoformat()})
            if event == "started":
                return "started"
            saved, status = self._saved(request_id), "started"
        if status == "started":
            if event == "started":
                return "duplicate"
            if event == "progress":
                self._progress[request_id] = {"pages": message["pages"], "products": message["products"],
                                              "total": message.get("total"), "sent_at": message["sent_at"]}
                while len(self._progress) > 16:
                    self._progress.pop(next(iter(self._progress)))
                return "progress"
            if event == "failed":
                self._record(request_id, "failed", status="failed", severity="error",
                             title="FEED scan failed",
                             summary="The home PC scan did not complete (%s). The previous completed results are unchanged."
                             % message["reason"].replace("_", " "), detail={"reason": message["reason"]})
                return "failed"
            detail = {"request_id": request_id, **{key: message[key] for key in (
                "products", "new", "price_changes", "published_version")}, "finished_at": message["sent_at"]}
            self._record(request_id, "result", status="completed", severity="info",
                         title="FEED scan complete",
                         summary=f"{detail['products']} products, {detail['new']} new, {detail['price_changes']} price changes.",
                         detail=detail)
            return "completed"
        # A terminal state already exists. Never revive or overwrite it.
        if event == "progress" and status in {"completed", "failed"}:
            return "ignored"  # progress is never an outcome and never reopens a closed scan
        if status == "completed":
            if event != "completed":
                return "ignored"  # harmless reordering after the outcome
            if all(saved["result"].get(key) == message[key] for key in (
                    "products", "new", "price_changes", "published_version")):
                return "duplicate"
            self._review(request_id, "conflict", "The same scan reported different results.")
            return "needs_review"
        if status == "failed" and "failed" in saved and event != "completed":
            return "ignored"
        if status != "needs_review":
            self._review(request_id, "late_message", "A worker reply arrived after the scan was closed.")
        return "needs_review"

    def _delete(self, receipt):
        try:
            self.client.delete_message(QueueUrl=self.result_url, ReceiptHandle=receipt)
        except Exception:
            raise FeedTriggerError("FEED scan result could not be acknowledged after Activity recording.") from None


# --- PC side -----------------------------------------------------------------

class FeedScanWorker:
    """Consume start requests; refuse stale ones; run an injected scraper.

    ``scrape(progress)`` runs the local scraper (``scripts.run_feed_local.run``
    with ``scrape=True`` in production) and returns {products, new,
    price_changes}; it may call ``progress(pages, products[, total])`` (total
    only when really known; progress messages are never an outcome). ``publish()``
    publishes the completed validated pair and returns its 32-hex version.
    The request message is deleted before anything runs (at most once): a
    request is never retried, and an expired one is only refused.
    """

    PROGRESS_INTERVAL = timedelta(seconds=5)

    def __init__(self, *, client, request_url, result_url, scrape, publish, now=None):
        self.request_url, self.result_url = queue_urls(request_url, result_url)
        self.client, self.scrape, self.publish = client, scrape, publish
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.seen = []

    def poll_once(self):
        try:
            messages = self.client.receive_message(QueueUrl=self.request_url, MaxNumberOfMessages=1,
                                                   WaitTimeSeconds=20, VisibilityTimeout=60).get("Messages", [])
            if not messages:
                return "idle"
            message = messages[0]
            receipt = message["ReceiptHandle"]
            if not isinstance(receipt, str) or not receipt:
                raise ValueError
        except Exception:
            raise FeedTriggerError("FEED scan request queue could not be read.") from None
        try:
            request = parse_request(message.get("Body"), now=self.now())
            if request["request_id"] in self.seen:
                raise ValueError
        except (ValueError, TypeError):
            self._delete(receipt)
            return "refused"  # stale, malformed or repeated: never run
        self._delete(receipt)  # at most once, before any work or acknowledgement
        self.seen = (self.seen + [request["request_id"]])[-128:]
        if _now(self.now()) >= _date(request["expires_at"]):
            return "refused"
        self._send(request, "started")
        return self._run(request)

    def _run(self, request):
        last = [None]

        def progress(pages, products, total=None):
            when = _now(self.now())
            try:
                _count(pages, MAX_PAGES), _count(products, MAX_PRODUCTS)
                if total is not None and _count(total, MAX_PRODUCTS) < max(products, 1):
                    total = None  # an estimate below what was already found is not a total
            except ValueError:
                return
            if last[0] is not None and when - last[0] < self.PROGRESS_INTERVAL:
                return
            try:
                self._send(request, "progress", pages=pages, products=products,
                           **({} if total is None else {"total": total}))
                last[0] = when
            except FeedTriggerError:
                pass  # progress is optional; the outcome is not

        try:
            summary = self.scrape(progress)
            counts = [summary[key] for key in ("products", "new", "price_changes")]
            if any(type(value) is not int or value < 0 for value in counts):
                raise ValueError
        except Exception:
            self._send(request, "failed", reason="scrape_failed")
            return "failed"
        try:
            version = self.publish()
            if not isinstance(version, str) or not _VERSION_ID.match(version):
                raise ValueError
            self._send(request, "completed", products=counts[0], new=counts[1], price_changes=counts[2],
                       published_version=version)
        except FeedTriggerError:
            raise
        except Exception:
            self._send(request, "failed", reason="publish_failed")
            return "failed"
        return "completed"

    def _send(self, request, event, **fields):
        try:
            body = encode(result_message(request, event, now=self.now(), **fields))
            self.client.send_message(QueueUrl=self.result_url, MessageBody=body)
        except Exception:
            raise FeedTriggerError("FEED scan result could not be queued.") from None

    def _delete(self, receipt):
        try:
            self.client.delete_message(QueueUrl=self.request_url, ReceiptHandle=receipt)
        except Exception:
            raise FeedTriggerError("FEED scan request could not be acknowledged; nothing was run.") from None
