"""Reviewed, ID-scoped Sheet retry rehearsal for an isolated phone database.

The caller supplies a fake/copied-Sheet retry callback. Neither the business
factory nor the default preview constructs this controller. A durable Activity
claim prevents a lost HTTP response or restart from replaying a possible write.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
import hmac
import json
from pathlib import Path
import secrets
import threading
import time
from uuid import UUID

from flask import jsonify, request, session
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from services.activity_events import record_activity
from services.database_config import DEFAULT_SQLITE_PATH
from services.database_tables import activity_events, inventory_units
from services.inventory_repository import is_valid_inventory_id
from services.inventory_service import InventoryRetryResult
from mobile_app.copied_sheet_retry import CopiedSheetRetry


REVIEW_SECONDS = 600
PENDING = frozenset({"pending", "retry_pending"})


def _owner(value):
    if not isinstance(value, str) or not value or len(value) > 128 or not all(
            char.isascii() and (char.isalnum() or char in "_-") for char in value):
        raise ValueError("Use a signed-in app owner.")
    return value


def _request_id(value):
    try:
        parsed = UUID(value)
    except (AttributeError, TypeError, ValueError):
        raise ValueError("Use a new app request UUID.") from None
    if not isinstance(value, str) or parsed.version != 4 or parsed.hex != value:
        raise ValueError("Use a new app request UUID.")
    return value


def _inventory_id(value):
    if not is_valid_inventory_id(value):
        raise ValueError("Use an exact permanent inventory ID.")
    return value


def _digest(row):
    data = json.dumps(dict(row), sort_keys=True, default=str, separators=(",", ":"))
    return sha256(data.encode("utf-8")).hexdigest()


def _keys(request_id):
    return f"sheet-retry:{request_id}:started", f"sheet-retry:{request_id}:result"


class IsolatedSheetRetry:
    """One-at-a-time fake-Sheet retries; construction starts no work."""

    def __init__(self, *, engine, scope, test_database_path, retry_fn):
        if scope != "isolated_test" or not callable(retry_fn) or not test_database_path:
            raise ValueError("Sheet retry requires an isolated fake-Sheet callback.")
        path = Path(test_database_path).resolve()
        default = DEFAULT_SQLITE_PATH.resolve()
        if (engine.dialect.name != "sqlite" or not engine.url.database
                or engine.url.database == ":memory:" or engine.url.query
                or Path(engine.url.database).resolve() != path or not path.is_file()
                or path == default or (default.is_file() and path.samefile(default))):
            raise ValueError("Sheet retry requires an existing separate SQLite database.")
        self.engine = engine
        self.retry_fn = retry_fn
        self._signer = URLSafeTimedSerializer(secrets.token_bytes(32), salt="isolated-sheet-retry")
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="inventoryiq-test-sheet-retry")
        self._active = set()
        self._active_ids = set()
        self._planned = {}
        self._lock = threading.RLock()

    def _unit(self, connection, inventory_id):
        return connection.execute(select(inventory_units).where(
            inventory_units.c.inventory_id == inventory_id)).mappings().one_or_none()

    def review(self, *, owner, inventory_id):
        owner, inventory_id = _owner(owner), _inventory_id(inventory_id)
        with self.engine.connect() as connection:
            unit = self._unit(connection, inventory_id)
        if unit is None:
            raise ValueError("Inventory ID was not found in the test database.")
        if unit["identity_hold"] or unit["sheet_sync_status"] not in PENDING:
            raise ValueError("This test unit is not eligible for a Sheet retry.")
        reviewed = {"owner": owner, "inventory_id": inventory_id, "before": _digest(unit)}
        copied_changes = None
        if type(self.retry_fn) is CopiedSheetRetry:
            reviewed["sheet_before"], copied_changes = self.retry_fn.review_plan(inventory_id)
        token = self._signer.dumps(reviewed)
        return {"scope": "isolated_test", "inventory_id": inventory_id,
                "sheet_sync_status": unit["sheet_sync_status"],
                "sheet_pending_fields": unit["sheet_pending_fields"],
                **({"copied_sheet_changes": copied_changes} if copied_changes is not None else {}),
                "review_token": token, "expires_in_seconds": REVIEW_SECONDS}

    def confirm(self, *, owner, inventory_id, request_id, review_token):
        owner, inventory_id, request_id = (_owner(owner), _inventory_id(inventory_id),
                                           _request_id(request_id))
        started_key, _ = _keys(request_id)
        with self._lock:
            with self.engine.begin() as connection:
                prior = connection.execute(select(activity_events.c.detail).where(
                    activity_events.c.event_key == started_key)).scalar_one_or_none()
                if prior is not None:
                    if prior != f"Owner: {owner}\nInventory ID: {inventory_id}":
                        raise ValueError("This request ID belongs to another test retry.")
                    # Reuse this transaction: repository SQLite engines acquire
                    # the writer lock even for reads, so a second connection
                    # would wait on our own transaction during a lost-reply retry.
                    result_status = connection.execute(select(activity_events.c.status).where(
                        activity_events.c.event_key == _keys(request_id)[1])).scalar_one_or_none()
                    return {"request_id": request_id, "status": result_status or (
                        "running" if request_id in self._active else "needs_review")}
                if inventory_id in self._active_ids:
                    raise ValueError("A test retry for this inventory ID is already running.")
                try:
                    if not isinstance(review_token, str) or len(review_token) > 1024:
                        raise BadSignature("invalid")
                    reviewed = self._signer.loads(review_token, max_age=REVIEW_SECONDS)
                except (BadSignature, SignatureExpired):
                    raise ValueError("Review this test unit again before retrying.") from None
                if (not isinstance(reviewed, dict) or reviewed.get("owner") != owner
                        or reviewed.get("inventory_id") != inventory_id):
                    raise ValueError("Review this test unit again before retrying.")
                unit = self._unit(connection, inventory_id)
                if (unit is None or unit["identity_hold"]
                        or unit["sheet_sync_status"] not in PENDING
                        or _digest(unit) != reviewed.get("before")):
                    raise ValueError("The test unit changed. Review it again before retrying.")
                if (type(self.retry_fn) is CopiedSheetRetry
                        and reviewed.get("sheet_before") != self.retry_fn.review_snapshot(
                            inventory_id, connection=connection)):
                    raise ValueError("The copied Sheet changed. Review the test retry again.")
                inserted = connection.execute(insert(activity_events).values(
                    event_key=started_key, kind="manual.sheet_retry", status="started",
                    severity="info", title="Test Sheet retry started",
                    summary=f"Sheet retry requested for test unit {inventory_id}.",
                    detail=f"Owner: {owner}\nInventory ID: {inventory_id}",
                    action_url=f"/stock/{inventory_id}",
                    occurred_at=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                ).on_conflict_do_nothing(index_elements=[activity_events.c.event_key])
                  .returning(activity_events.c.id)).scalar_one_or_none()
            if inserted is not None:
                self._active.add(request_id)
                self._active_ids.add(inventory_id)
                self._planned[request_id] = reviewed
        if inserted is None:
            return self.status(owner=owner, request_id=request_id)
        try:
            self._pool.submit(self._run, inventory_id, request_id)
        except RuntimeError:
            with self._lock:
                self._active.discard(request_id)
                self._active_ids.discard(inventory_id)
                self._planned.pop(request_id, None)
            return {"request_id": request_id, "status": "needs_review"}
        return {"request_id": request_id, "status": "running"}

    def _run(self, inventory_id, request_id):
        _, result_key = _keys(request_id)
        try:
            with self.engine.connect() as connection:
                current = self._unit(connection, inventory_id)
            if (current is None or current["identity_hold"]
                    or current["sheet_sync_status"] not in PENDING
                    or _digest(current) != self._planned[request_id]["before"]):
                status = "needs_review"
                results = None
            else:
                if type(self.retry_fn) is CopiedSheetRetry:
                    results = self.retry_fn.run_reviewed(inventory_id,
                        self._planned[request_id]["sheet_before"], request_id)
                else:
                    results = self.retry_fn(inventory_id)
            if results is None:
                status = "needs_review"
            elif (not isinstance(results, list) or len(results) != 1
                    or not isinstance(results[0], InventoryRetryResult)
                    or results[0].inventory_id != inventory_id):
                status = "needs_review"
            else:
                result = results[0]
                with self.engine.connect() as connection:
                    saved = self._unit(connection, inventory_id)
                status = ("succeeded" if result.sheet_synced and not result.already_synced
                          and saved is not None and saved["sheet_sync_status"] == "synced"
                          else "needs_review")
        except Exception:
            status = "needs_review"
        try:
            with self.engine.begin() as connection:
                record_activity(connection, event_key=result_key, kind="manual.sheet_retry",
                    status=status, severity="info" if status == "succeeded" else "warning",
                    title="Test Sheet retry result",
                    summary=f"Sheet retry for test unit {inventory_id} {status.replace('_', ' ')}.",
                    action_url=f"/stock/{inventory_id}")
        finally:
            with self._lock:
                self._active.discard(request_id)
                self._active_ids.discard(inventory_id)
                self._planned.pop(request_id, None)

    def status(self, *, owner, request_id):
        owner, request_id = _owner(owner), _request_id(request_id)
        started_key, result_key = _keys(request_id)
        with self.engine.connect() as connection:
            rows = connection.execute(select(activity_events.c.event_key, activity_events.c.detail,
                                             activity_events.c.status).where(
                activity_events.c.event_key.in_((started_key, result_key)))).all()
        saved = {row.event_key: row for row in rows}
        started = saved.get(started_key)
        if started is None or not started.detail.startswith(f"Owner: {owner}\nInventory ID: "):
            return None
        result = saved.get(result_key)
        if result is not None:
            return {"request_id": request_id, "status": result.status}
        with self._lock:
            running = request_id in self._active
        return {"request_id": request_id, "status": "running" if running else "needs_review"}

    def close(self):
        self._pool.shutdown(wait=True, cancel_futures=True)


def register_sheet_retry(app, *, controller=None):
    if controller is not None and not isinstance(controller, IsolatedSheetRetry):
        raise ValueError("Supply an explicit isolated Sheet retry controller.")

    def access(*, writing=False):
        authenticated_at = session.get("authenticated_at")
        if (not isinstance(authenticated_at, (int, float))
                or not 0 <= time.time() - authenticated_at < 12 * 60 * 60):
            return jsonify(error="Sign in to the isolated preview."), 401
        origin = request.host_url.rstrip("/")
        supplied = request.headers.get("Origin")
        if (not request.is_secure or request.headers.get("X-Scan-Request") != "1"
                or request.headers.get("Sec-Fetch-Site") == "cross-site"
                or (writing and supplied != origin)
                or (supplied is not None and supplied != origin)):
            return jsonify(error="Open test Sheet retry from this app."), 403
        if writing:
            expected = session.get("sheet_retry_csrf")
            provided = request.headers.get("X-CSRF-Token", "")
            if (not isinstance(expected, str) or not hmac.compare_digest(
                    provided.encode("utf-8"), expected.encode("ascii"))):
                return jsonify(error="Reload Operations before retrying a test unit."), 403

    @app.get("/api/operations/sheet-retry/config")
    def sheet_retry_config():
        rejected = access()
        if rejected is not None:
            return rejected
        if request.args:
            return jsonify(error="Configuration takes no parameters."), 400
        if controller is None:
            return jsonify(enabled=False)
        if "sheet_retry_csrf" not in session:
            session["sheet_retry_csrf"] = secrets.token_urlsafe(32)
        return jsonify(enabled=True, scope="isolated_test", csrf_token=session["sheet_retry_csrf"])

    @app.post("/api/operations/sheet-retry/review")
    def sheet_retry_review():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Test Sheet retry is disabled."), 503
        if request.content_length is None or request.content_length > 256 or not request.is_json or request.args:
            return jsonify(error="Review one test inventory ID."), 400
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"scope", "inventory_id"} or body["scope"] != "isolated_test":
            return jsonify(error="Review one test inventory ID."), 400
        try:
            return jsonify(**controller.review(owner="preview-owner", inventory_id=body["inventory_id"]))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception:
            return jsonify(error="Test Sheet retry review is unavailable."), 503

    @app.post("/api/operations/sheet-retry/confirm")
    def sheet_retry_confirm():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Test Sheet retry is disabled."), 503
        if request.content_length is None or request.content_length > 1500 or not request.is_json or request.args:
            return jsonify(error="Confirm one reviewed test retry."), 400
        body = request.get_json(silent=True)
        if (not isinstance(body, dict) or set(body) != {"scope", "inventory_id", "request_id", "review_token"}
                or body["scope"] != "isolated_test"):
            return jsonify(error="Confirm one reviewed test retry."), 400
        try:
            result = controller.confirm(owner="preview-owner", inventory_id=body["inventory_id"],
                                        request_id=body["request_id"], review_token=body["review_token"])
            return jsonify(**result), 202
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error="Test Sheet retry outcome is uncertain. Check Activity."), 503

    @app.get("/api/operations/sheet-retry/<request_id>")
    def sheet_retry_status(request_id):
        rejected = access()
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Test Sheet retry is disabled."), 503
        if request.args:
            return jsonify(error="Status takes no parameters."), 400
        try:
            result = controller.status(owner="preview-owner", request_id=request_id)
        except ValueError:
            return jsonify(error="Test retry was not found."), 404
        except Exception:
            return jsonify(error="Test retry status is unavailable."), 503
        return jsonify(**result) if result is not None else (jsonify(error="Test retry was not found."), 404)
