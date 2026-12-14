"""Isolated, opt-in request/result bridge for one local catalogue style check.

Only the app submits requests. The home PC reads its completed FEED snapshot and
uses the existing read-only StockX profitability service. Results are reduced
to typed fields before leaving the PC; the app records them in Activity before
acknowledging a queue result. No production factory or queue is configured.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import threading
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import select

from mobile_app.feed_sync import read_completed_feed_pair
from services.activity_events import ActivityStore, record_activity
from services.database_config import DEFAULT_SQLITE_PATH
from services.database_tables import activity_events


VERSION = 1
MAX_BODY_BYTES = 4096
REQUEST_SECONDS = 600
STYLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,79}\Z")
SAFE_TEXT = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()/+-]{0,119}\Z")


class CatalogueBridgeError(RuntimeError):
    pass


def _now(value=None):
    value = value or datetime.now(timezone.utc)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Catalogue messages need an aware timestamp.")
    return value.astimezone(timezone.utc)


def _date(value):
    if not isinstance(value, str):
        raise ValueError("Invalid catalogue timestamp.")
    try:
        return _now(datetime.fromisoformat(value))
    except ValueError:
        raise ValueError("Invalid catalogue timestamp.") from None


def _uuid(value):
    try:
        parsed = UUID(value)
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Use an app request UUID.") from None
    if not isinstance(value, str) or parsed.version != 4 or parsed.hex != value:
        raise ValueError("Use an app request UUID.")
    return value


def _style(value):
    if not isinstance(value, str) or not STYLE.fullmatch(value):
        raise ValueError("Use one saved catalogue style code.")
    return value


def _discount(value):
    if not isinstance(value, str) or len(value) > 8 or not re.fullmatch(r"\d{1,2}(?:\.\d{1,2})?", value):
        raise ValueError("Discount must be a CAD percentage from 0 to below 100.")
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise ValueError("Discount must be a CAD percentage from 0 to below 100.") from None
    if not amount.is_finite() or amount >= 100:
        raise ValueError("Discount must be a CAD percentage from 0 to below 100.")
    return format(amount.normalize(), "f")


def encode(value):
    try:
        body = json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        if len(body.encode("utf-8")) > MAX_BODY_BYTES:
            raise ValueError
        return body
    except (TypeError, ValueError):
        raise ValueError("Catalogue message is invalid or oversized.") from None


def _body(value, fields):
    try:
        if isinstance(value, str):
            if len(value.encode("utf-8")) > MAX_BODY_BYTES:
                raise ValueError
            value = json.loads(value, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        if not isinstance(value, dict) or set(value) != set(fields) or type(value.get("version")) is not int or value["version"] != VERSION:
            raise ValueError
        encode(value)
        return value
    except (TypeError, ValueError, KeyError):
        raise ValueError("Catalogue message has an unsupported schema.") from None


def request_message(request_id, style_code, discount_percent, *, now=None):
    now = _now(now)
    return {
        "version": VERSION, "request_id": _uuid(request_id),
        "style_code": _style(style_code).upper(), "discount_percent": _discount(discount_percent),
        "created_at": now.isoformat(), "expires_at": (now + timedelta(seconds=REQUEST_SECONDS)).isoformat(),
    }


def parse_request(body, *, now=None):
    now = _now(now)
    value = _body(body, ("version", "request_id", "style_code", "discount_percent", "created_at", "expires_at"))
    created, expires = _date(value["created_at"]), _date(value["expires_at"])
    if (_uuid(value["request_id"]) != value["request_id"] or _style(value["style_code"]) != value["style_code"]
            or _discount(value["discount_percent"]) != value["discount_percent"]
            or not created < expires <= created + timedelta(seconds=REQUEST_SECONDS)
            or created > now + timedelta(seconds=5) or expires <= now):
        raise ValueError("Catalogue request identity or deadline is invalid.")
    return value


def _candidate(value, expected_style):
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"style_code", "product", "size", "estimated_profit_cad"}:
        raise ValueError("Catalogue candidate has invalid fields.")
    if value["style_code"] != expected_style:
        raise ValueError("Catalogue candidate has the wrong style.")
    for name in ("product", "size"):
        if not isinstance(value[name], str) or not SAFE_TEXT.fullmatch(value[name]):
            raise ValueError("Catalogue candidate text is unsafe.")
    money = value["estimated_profit_cad"]
    if not isinstance(money, str) or not re.fullmatch(r"\d{1,8}\.\d{2}", money):
        raise ValueError("Catalogue profit is invalid.")
    return value


def result_message(request, *, status, candidate=None, now=None):
    now = _now(now)
    request = parse_request(request, now=min(now, _date(request["expires_at"]) - timedelta(microseconds=1)))
    if status not in {"completed", "unavailable"} or (status == "unavailable" and candidate is not None):
        raise ValueError("Catalogue result status is invalid.")
    candidate = _candidate(candidate, request["style_code"])
    return {
        "version": VERSION, "request_id": request["request_id"],
        "style_code": request["style_code"], "discount_percent": request["discount_percent"],
        "status": status, "candidate": candidate, "finished_at": now.isoformat(),
    }


def parse_result(body, *, expected_request, now=None):
    now = _now(now)
    value = _body(body, ("version", "request_id", "style_code", "discount_percent", "status", "candidate", "finished_at"))
    request = parse_request(expected_request, now=min(now, _date(expected_request["expires_at"]) - timedelta(microseconds=1)))
    if any(value[name] != request[name] for name in ("request_id", "style_code", "discount_percent")):
        raise ValueError("Catalogue result does not match its request.")
    finished = _date(value["finished_at"])
    if (finished < _date(request["created_at"]) - timedelta(seconds=5)
            or finished > now + timedelta(seconds=5)
            or finished > _date(request["expires_at"]) + timedelta(seconds=60)
            or now - finished > timedelta(hours=1)
            or value["status"] not in {"completed", "unavailable"}
            or (value["status"] == "unavailable" and value["candidate"] is not None)):
        raise ValueError("Catalogue result is stale or invalid.")
    _candidate(value["candidate"], request["style_code"])
    return value


def queue_urls(request_url, result_url, *, region="ca-central-1"):
    try:
        accounts = []
        for value in (request_url, result_url):
            parsed = urlsplit(value)
            if (parsed.scheme != "https" or parsed.netloc != f"sqs.{region}.amazonaws.com"
                    or parsed.query or parsed.fragment or not re.fullmatch(r"/[0-9]{12}/[A-Za-z0-9_-]{1,80}", parsed.path)):
                raise ValueError
            accounts.append(parsed.path.split("/")[1])
        if request_url == result_url or accounts[0] != accounts[1]:
            raise ValueError
        return request_url, result_url
    except (TypeError, ValueError, AttributeError):
        raise ValueError("Configure distinct regional catalogue queues in one AWS account.") from None


class CatalogueWorker:
    """Consume one exact saved style per message, with no remote write path."""

    def __init__(self, *, client, request_url, result_url, snapshot_directory, load_token, check, now=None, journal=None,
                 bulk_check=None, bulk_journal=None):
        self.request_url, self.result_url = queue_urls(request_url, result_url)
        self.client, self.directory = client, Path(snapshot_directory)
        self.load_token, self.check = load_token, check
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.completed = {}
        self.journal = journal
        self.bulk_check, self.bulk_journal = bulk_check, bulk_journal

    def poll_once(self):
        try:
            messages = self.client.receive_message(QueueUrl=self.request_url, MaxNumberOfMessages=1,
                                                   WaitTimeSeconds=20, VisibilityTimeout=600).get("Messages", [])
            if not messages:
                return "idle"
            message = messages[0]
            receipt = message["ReceiptHandle"]
            if not isinstance(receipt, str) or not receipt:
                raise ValueError
        except Exception:
            raise CatalogueBridgeError("Catalogue request queue could not be read.") from None
        try:
            preview = json.loads(message.get("Body", ""))
        except (ValueError, TypeError):
            preview = None
        if isinstance(preview, dict) and preview.get("version") == 2:
            return self._bulk_page(message, receipt)
        try:
            request = parse_request(message.get("Body"), now=self.now())
        except (ValueError, TypeError):
            self._delete(receipt)
            return "discarded"
        body = encode(request)
        cached = self.completed.get(request["request_id"])
        if cached is not None and cached[0] != body:
            self._delete(receipt)
            return "discarded"
        if cached is None:
            saved = self.journal.claim(request, now=self.now()) if self.journal else None
            if saved is not None:
                self.completed[request["request_id"]] = (body, saved)
                return self._deliver(receipt, saved)
            try:
                snapshot, _ = read_completed_feed_pair(
                    self.directory / "catalogue_snapshot.json", self.directory / "new_products.json")
                rows = snapshot.get("products")
                if not isinstance(rows, dict):
                    raise ValueError
                matches = [row for row in rows.values() if isinstance(row, dict) and any(
                    isinstance(code, str) and code.casefold() == request["style_code"].casefold()
                    for code in (row.get("style_codes") if isinstance(row.get("style_codes"), list) else []))]
                if not 1 <= len(matches) <= 10:
                    raise ValueError
                self.load_token()
                checked = self.check(Decimal(request["discount_percent"]), products=matches)
                if (checked.scanned_style_codes != 1 or checked.stockx_error_style_codes
                        or checked.unresolved_style_codes or len(checked.candidates) > 1):
                    raise ValueError
                candidate = None
                if checked.candidates:
                    item = checked.candidates[0]
                    amount = Decimal(str(item.estimated_profit))
                    if not amount.is_finite() or amount < 0:
                        raise ValueError
                    candidate = {"style_code": item.style_code, "product": item.product,
                                 "size": item.best_size,
                                 "estimated_profit_cad": format(amount.quantize(Decimal("0.01")), ".2f")}
                result = result_message(request, status="completed", candidate=candidate, now=self.now())
            except Exception:
                result = result_message(request, status="unavailable", now=self.now())
            result_body = encode(result)
            if self.journal:
                result_body = self.journal.finish(request, result, now=self.now())
            self.completed[request["request_id"]] = (body, result_body)
            while len(self.completed) > 128:
                self.completed.pop(next(iter(self.completed)))
        else:
            result_body = cached[1]
        return self._deliver(receipt, result_body)

    def _bulk_page(self, message, receipt):
        from mobile_app.catalogue_bulk_protocol import parse_request, parse_result, result_message
        try:
            request = parse_request(message.get("Body"), now=self.now())
        except (ValueError, TypeError):
            self._delete(receipt)
            return "discarded"
        if self.bulk_journal is None:
            raise CatalogueBridgeError("Bulk catalogue journal is not configured.")
        try:
            saved = self.bulk_journal.claim(request, now=self.now())
            if saved is None:
                try:
                    if self.bulk_check is None:
                        raise ValueError
                    page = self.bulk_check(request)
                    result = result_message(request, page=page, now=self.now())
                    parse_result(result, expected_request=request, now=self.now())
                except Exception:
                    result = result_message(request, error="unavailable", now=self.now())
                saved = self.bulk_journal.finish(request, result, now=self.now())
            self.client.send_message(QueueUrl=self.result_url, MessageBody=saved)
        except Exception:
            raise CatalogueBridgeError("Bulk page could not be saved or queued; request remains unacknowledged.") from None
        self._delete(receipt)
        return "completed" if json.loads(saved)["error"] is None else "unavailable"

    def _deliver(self, receipt, result_body):
        try:
            self.client.send_message(QueueUrl=self.result_url, MessageBody=result_body)
        except Exception:
            raise CatalogueBridgeError("Catalogue result could not be queued; request remains unacknowledged.") from None
        self._delete(receipt)
        return "completed" if json.loads(result_body)["status"] == "completed" else "unavailable"

    def _delete(self, receipt):
        try:
            self.client.delete_message(QueueUrl=self.request_url, ReceiptHandle=receipt)
        except Exception:
            raise CatalogueBridgeError("Catalogue request could not be acknowledged.") from None


class CatalogueBridge:
    """App owner of catalogue style checks: Activity events plus an injected queue client.

    It reads and writes only ``activity_events``; it never touches inventory,
    prices, listings, Sheets or StockX. Every outcome is keyed by the app
    request ID (``catalogue:<id>:<suffix>``), so replays converge on one saved
    result and a different result for the same ID becomes a review item. Use the
    isolated or business subclass; each checks its own database scope.
    """

    def __init__(self, *, engine, client, request_url, result_url, now=None):
        self.request_url, self.result_url = queue_urls(request_url, result_url)
        self.engine, self.client = engine, client
        self.activity = ActivityStore(engine)
        self.now = now or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._sweep_after = 0

    def submit(self, *, owner, request_id, style_code, discount_percent):
        if not isinstance(owner, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", owner):
            raise ValueError("Use an authenticated app owner.")
        request = request_message(request_id, style_code, discount_percent, now=self.now())
        start_key = f"catalogue:{request_id}:started"
        with self.engine.connect() as connection:
            existing = connection.execute(select(activity_events.c.detail).where(
                activity_events.c.event_key == start_key)).scalar_one_or_none()
            queue_failed = connection.execute(select(activity_events.c.id).where(
                activity_events.c.event_key == f"catalogue:{request_id}:queue_failed")).scalar_one_or_none()
        if existing is not None:
            saved = json.loads(existing)
            if saved["owner"] != owner or any(saved["request"][key] != request[key] for key in (
                    "style_code", "discount_percent")):
                raise ValueError("Catalogue request ID was reused for different details.")
            # An SQS send can be ambiguous at a crash boundary. Never resend
            # this ID automatically or claim it was definitely queued.
            return {"request_id": request_id,
                    "status": "queue_failed" if queue_failed is not None else "submission_unknown"}
        self.activity.record(event_key=start_key, kind="catalogue.check", status="started", severity="info",
                             title="Catalogue style check started", summary=f"Checking saved style {style_code}.",
                             detail=encode({"owner": owner, "request": request}), action_url="/activity")
        try:
            self.client.send_message(QueueUrl=self.request_url, MessageBody=encode(request))
        except Exception:
            self.activity.record(event_key=f"catalogue:{request_id}:queue_failed", kind="catalogue.check",
                                 status="failed", severity="error", title="Catalogue check could not start",
                                 summary="The local catalogue worker request could not be queued. Start a new check later.",
                                 action_url="/activity")
            raise CatalogueBridgeError("Catalogue check could not be queued. Retry later with a new request ID.") from None
        return {"request_id": request_id, "status": "queued"}

    def status(self, *, owner, request_id):
        """Read the owner's durable Activity events; never query the PC or StockX."""
        _uuid(request_id)
        if not isinstance(owner, str) or not owner:
            raise ValueError("Use an authenticated app owner.")
        prefix = f"catalogue:{request_id}:"
        with self.engine.connect() as connection:
            rows = connection.execute(select(activity_events.c.event_key, activity_events.c.detail).where(
                activity_events.c.event_key.in_([
                    prefix + "started", prefix + "queue_failed", prefix + "result",
                    prefix + "conflict", prefix + "invalid_result", prefix + "timeout",
                ]))).all()
        saved = {key: detail for key, detail in rows}
        started = saved.get(prefix + "started")
        if started is None or json.loads(started).get("owner") != owner:
            return None
        if prefix + "conflict" in saved or prefix + "invalid_result" in saved:
            return {"request_id": request_id, "status": "needs_review", "candidate": None}
        if prefix + "result" in saved:
            result = json.loads(saved[prefix + "result"])
            return {"request_id": request_id, "status": result["status"],
                    "candidate": result["candidate"]}
        if prefix + "timeout" in saved:
            return {"request_id": request_id, "status": "needs_review", "candidate": None}
        if prefix + "queue_failed" in saved:
            return {"request_id": request_id, "status": "queue_failed", "candidate": None}
        return {"request_id": request_id, "status": "pending", "candidate": None}

    def sweep_expired(self, *, after=0, limit=100):
        """Mark expired accepted requests with no terminal Activity outcome.

        This inspects only the database. A caller can walk ``next_after`` until
        it is null, then restart from zero on a later sweep. It never sends a
        queue message or repeats an external check.
        """
        if type(after) is not int or not 0 <= after <= 9_223_372_036_854_775_807:
            raise ValueError("Use a valid catalogue sweep cursor.")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Sweep 1 to 100 catalogue requests at a time.")
        now = _now(self.now())
        reviewed = 0
        with self.engine.connect() as connection:
            # SQLite's immediate transaction serializes this check with result
            # Activity writes. The fixed batch cap keeps the lock brief. On
            # PostgreSQL the unique event key still allows one timeout row, and
            # status() lets a late result outrank a timeout.
            if connection.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                rows = connection.execute(select(
                    activity_events.c.id, activity_events.c.event_key, activity_events.c.detail,
                ).where(
                    activity_events.c.kind == "catalogue.check",
                    activity_events.c.status == "started",
                    activity_events.c.id > after,
                ).order_by(activity_events.c.id).limit(limit + 1)).mappings().all()
                for row in rows[:limit]:
                    key = row["event_key"]
                    if not isinstance(key, str) or not key.startswith("catalogue:") or not key.endswith(":started"):
                        continue
                    try:
                        request_id = _uuid(key[len("catalogue:"):-len(":started")])
                        saved = json.loads(row["detail"])
                        if saved["request"]["request_id"] != request_id:
                            continue
                        expires = _date(saved["request"]["expires_at"])
                    except (TypeError, ValueError, KeyError, json.JSONDecodeError):
                        continue
                    if expires > now:
                        continue
                    prefix = f"catalogue:{request_id}:"
                    terminal = connection.execute(select(activity_events.c.id).where(
                        activity_events.c.event_key.in_([
                            prefix + "result", prefix + "conflict", prefix + "invalid_result",
                            prefix + "queue_failed", prefix + "timeout",
                        ])).limit(1)).first()
                    if terminal is not None:
                        continue
                    record_activity(connection, event_key=prefix + "timeout", kind="catalogue.check",
                                    status="needs_review", severity="warning",
                                    title="Catalogue check timed out",
                                    summary="No worker result was recorded before the request deadline. Review the PC worker before retrying.",
                                    action_url="/activity")
                    reviewed += 1
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        next_after = rows[limit - 1]["id"] if len(rows) > limit else None
        return {"reviewed": reviewed, "next_after": next_after}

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
            raise CatalogueBridgeError("Catalogue result queue could not be read.") from None
        try:
            preview = json.loads(message.get("Body", ""))
        except (ValueError, TypeError):
            preview = None
        if isinstance(preview, dict) and preview.get("version") == 2:
            from mobile_app.catalogue_bulk_coordinator import receive
            return receive(self, message.get("Body"), receipt)
        known_request_id = None
        try:
            raw = message.get("Body")
            if isinstance(raw, str) and len(raw.encode("utf-8")) <= MAX_BODY_BYTES:
                preview = json.loads(raw, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            elif isinstance(raw, dict):
                preview = raw
            else:
                preview = None
            if isinstance(preview, dict):
                try:
                    possible_id = _uuid(preview.get("request_id"))
                    with self.engine.connect() as connection:
                        possible_start = connection.execute(select(activity_events.c.detail).where(
                            activity_events.c.event_key == f"catalogue:{possible_id}:started")).scalar_one_or_none()
                    if possible_start is not None:
                        known_request_id = possible_id
                except ValueError:
                    pass
            body = _body(raw, ("version", "request_id", "style_code", "discount_percent",
                                               "status", "candidate", "finished_at"))
            if known_request_id is None:
                self._delete(receipt)
                return "discarded"
            request = json.loads(possible_start)["request"]
            result = parse_result(body, expected_request=request, now=self.now())
        except (ValueError, TypeError, KeyError, json.JSONDecodeError):
            if known_request_id is not None:
                self.activity.record(event_key=f"catalogue:{known_request_id}:invalid_result",
                                     kind="catalogue.check", status="needs_review", severity="warning",
                                     title="Catalogue check returned an invalid result",
                                     summary="A worker reply did not match its saved request. Review before retrying.",
                                     action_url="/activity")
            self._delete(receipt)
            return "needs_review" if known_request_id is not None else "discarded"
        candidate = result["candidate"]
        status = result["status"]
        result_key = f"catalogue:{result['request_id']}:result"
        result_detail = encode(result)
        with self.engine.connect() as connection:
            prior = connection.execute(select(activity_events.c.detail).where(
                activity_events.c.event_key == result_key)).scalar_one_or_none()
        if prior is not None and prior != result_detail:
            self._record_conflict(result["request_id"])
            self._delete(receipt)
            return "needs_review"
        try:
            self.activity.record(event_key=result_key, kind="catalogue.check",
                                 status="completed" if status == "completed" else "needs_review",
                                 severity="info" if status == "completed" else "warning",
                                 title="Catalogue style check complete" if status == "completed" else "Catalogue style check needs review",
                                 summary=(f"{result['style_code']}: estimated CAD {candidate['estimated_profit_cad']} profit at size {candidate['size']}."
                                          if candidate else f"{result['style_code']}: " + (
                                              "no profitable candidate found." if status == "completed"
                                              else "market or saved catalogue data was unavailable.")),
                                 detail=result_detail, action_url="/activity")
        except ValueError:
            # Another result consumer may have won a race with different data.
            self._record_conflict(result["request_id"])
            self._delete(receipt)
            return "needs_review"
        self._delete(receipt)
        return status

    def _record_conflict(self, request_id):
        self.activity.record(event_key=f"catalogue:{request_id}:conflict", kind="catalogue.check",
                             status="needs_review", severity="warning",
                             title="Catalogue check returned conflicting results",
                             summary="The same request produced different results. Review it before using either estimate.",
                             action_url="/activity")

    def _delete(self, receipt):
        try:
            self.client.delete_message(QueueUrl=self.result_url, ReceiptHandle=receipt)
        except Exception:
            raise CatalogueBridgeError("Catalogue result could not be acknowledged after Activity recording.") from None


class IsolatedCatalogueBridge(CatalogueBridge):
    """App owner for fake-queue tests; no default or production configuration."""

    def __init__(self, *, engine, scope, test_database_path, client, request_url, result_url, now=None):
        if scope != "isolated_test" or not test_database_path:
            raise ValueError("Catalogue bridge requires an isolated test database.")
        path = Path(test_database_path).resolve()
        default = DEFAULT_SQLITE_PATH.resolve()
        is_default = path == default or (path.is_file() and default.is_file() and path.samefile(default))
        if (engine.dialect.name != "sqlite" or not engine.url.database or engine.url.database == ":memory:"
                or engine.url.query or Path(engine.url.database).resolve() != path
                or is_default or not path.is_file()):
            raise ValueError("Catalogue bridge requires an existing isolated SQLite file.")
        super().__init__(engine=engine, client=client, request_url=request_url, result_url=result_url, now=now)


class BusinessCatalogueBridge(CatalogueBridge):
    """Production owner on the shared PostgreSQL engine; Activity-only, injected by the reviewed handoff."""

    scope = "business"

    def __init__(self, *, engine, client, request_url, result_url, now=None):
        if engine.dialect.name != "postgresql":
            raise ValueError("The business catalogue bridge requires the shared PostgreSQL engine.")
        super().__init__(engine=engine, client=client, request_url=request_url, result_url=result_url, now=now)

    def sweep(self):
        """One bounded database-only sweep step; walks the saved cursor, restarting after the end."""
        with self._lock:
            result = self.sweep_expired(after=self._sweep_after, limit=100)
            self._sweep_after = result["next_after"] or 0
            from mobile_app.catalogue_bulk_coordinator import sweep
            sweep(self)
            return result
