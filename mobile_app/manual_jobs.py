"""Isolated app request identities for manual business-job rehearsals.

This module has no business-service factory or production activation path. A
caller supplies fake/copied-Sheet callbacks and an existing separate SQLite
test database. A saved start claim prevents replay after a lost HTTP reply or
process restart; an interrupted request is reviewed instead of retried.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hmac
from pathlib import Path
import re
import secrets
import threading
import time
from uuid import UUID

from flask import jsonify, request, session
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from mobile_app.job_scheduler import JobResult
from services.activity_events import record_activity
from services.database_config import DEFAULT_SQLITE_PATH
from services.database_tables import activity_events


ACTIONS = frozenset({"inventory_daily", "stockx_orders", "repricer_shadow"})
COUNT_LINES = re.compile(r"[A-Za-z ]+: [0-9]+(?:\n[A-Za-z ]+: [0-9]+)*\Z")


def _request_id(value):
    try:
        parsed = UUID(value)
    except (AttributeError, TypeError, ValueError):
        raise ValueError("Use a new app request UUID.") from None
    if not isinstance(value, str) or parsed.version != 4 or parsed.hex != value:
        raise ValueError("Use a new app request UUID.")
    return value


def _owner(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise ValueError("Use a signed-in app owner.")
    return value


def _keys(request_id):
    return f"manual:{request_id}:started", f"manual:{request_id}:result"


class IsolatedManualJobs:
    """Serial fake jobs with durable request claims; construction starts none."""

    def __init__(self, *, engine, scope, test_database_path, callbacks):
        if scope != "isolated_test" or not test_database_path:
            raise ValueError("Manual jobs require isolated_test storage.")
        path = Path(test_database_path).resolve()
        default = DEFAULT_SQLITE_PATH.resolve()
        if (engine.dialect.name != "sqlite" or not engine.url.database
                or engine.url.database == ":memory:" or engine.url.query
                or Path(engine.url.database).resolve() != path or not path.is_file()
                or path == default or (default.is_file() and path.samefile(default))):
            raise ValueError("Manual jobs require an existing separate SQLite database.")
        if not isinstance(callbacks, dict) or set(callbacks) != ACTIONS or not all(
                callable(callback) for callback in callbacks.values()):
            raise ValueError("Supply exactly three isolated fake job callbacks.")
        self.engine = engine
        self.callbacks = dict(callbacks)
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="inventoryiq-test-manual")
        self._active = set()
        self._lock = threading.Lock()

    def submit(self, *, owner, action, request_id):
        owner, request_id = _owner(owner), _request_id(request_id)
        if action not in ACTIONS:
            raise ValueError("Choose a prepared test job.")
        started_key, _ = _keys(request_id)
        # The unique Activity key is the durable claim. Concurrent submissions
        # can produce only one callback, even from separate test processes.
        with self.engine.begin() as connection:
            inserted = connection.execute(insert(activity_events).values(
                event_key=started_key, kind=f"manual.{action}", status="started",
                severity="info", title="Manual test job started",
                summary="A manual isolated test job was requested.",
                detail=f"Owner: {owner}\nAction: {action}", action_url="/activity",
                occurred_at=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            ).on_conflict_do_nothing(index_elements=[activity_events.c.event_key])
              .returning(activity_events.c.id)).scalar_one_or_none()
            if inserted is None:
                existing = connection.execute(select(activity_events.c.detail).where(
                    activity_events.c.event_key == started_key)).scalar_one()
                if existing != f"Owner: {owner}\nAction: {action}":
                    raise ValueError("This app request ID belongs to another job.")
        if inserted is None:
            return self.status(owner=owner, request_id=request_id)
        with self._lock:
            self._active.add(request_id)
        try:
            self._pool.submit(self._run, owner, action, request_id)
        except RuntimeError:
            with self._lock:
                self._active.discard(request_id)
            # The durable claim remains unresolved; never launch a second run.
            return {"request_id": request_id, "status": "needs_review"}
        return {"request_id": request_id, "status": "running"}

    def _run(self, owner, action, request_id):
        _, result_key = _keys(request_id)
        try:
            result = self.callbacks[action]()
            if not isinstance(result, JobResult):
                raise TypeError("Test job must return a safe JobResult.")
            status = result.status
            detail = result.detail if result.detail and COUNT_LINES.fullmatch(result.detail) else None
        except Exception:
            status, detail = "failed", None
        try:
            with self.engine.begin() as connection:
                record_activity(connection, event_key=result_key, kind=f"manual.{action}",
                    status=status, severity="error" if status == "failed" else
                    "warning" if status == "needs_review" else "info",
                    title="Manual test job result",
                    summary=f"Manual {action.replace('_', ' ')} {status.replace('_', ' ')}.",
                    detail=detail, action_url="/activity")
        finally:
            with self._lock:
                self._active.discard(request_id)

    def status(self, *, owner, request_id):
        owner, request_id = _owner(owner), _request_id(request_id)
        started_key, result_key = _keys(request_id)
        with self.engine.connect() as connection:
            rows = connection.execute(select(activity_events.c.event_key, activity_events.c.detail,
                                             activity_events.c.status).where(
                activity_events.c.event_key.in_((started_key, result_key)))).all()
        saved = {row.event_key: row for row in rows}
        started = saved.get(started_key)
        if started is None or not started.detail.startswith(f"Owner: {owner}\nAction: "):
            return None
        finished = saved.get(result_key)
        if finished is not None:
            return {"request_id": request_id, "status": finished.status,
                    "detail": finished.detail}
        with self._lock:
            running = request_id in self._active
        return {"request_id": request_id, "status": "running" if running else "needs_review",
                "detail": None}

    def close(self):
        self._pool.shutdown(wait=True, cancel_futures=True)


def register_manual_jobs(app, *, controller=None):
    """Expose only isolated fake-job controls behind the preview session."""
    if controller is not None and not isinstance(controller, IsolatedManualJobs):
        raise ValueError("Supply an explicit isolated manual job controller.")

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
            return jsonify(error="Open test jobs from this app."), 403
        if writing:
            expected = session.get("manual_jobs_csrf")
            supplied_token = request.headers.get("X-CSRF-Token", "")
            if (not isinstance(expected, str) or not hmac.compare_digest(
                    supplied_token.encode("utf-8"), expected.encode("ascii"))):
                return jsonify(error="Reload Operations before running a test job."), 403

    @app.get("/api/operations/manual/config")
    def manual_job_config():
        rejected = access()
        if rejected is not None:
            return rejected
        if request.args:
            return jsonify(error="Manual test job configuration takes no parameters."), 400
        if controller is None:
            return jsonify(enabled=False)
        if "manual_jobs_csrf" not in session:
            session["manual_jobs_csrf"] = secrets.token_urlsafe(32)
        return jsonify(enabled=True, scope="isolated_test", actions=sorted(ACTIONS),
                       csrf_token=session["manual_jobs_csrf"])

    @app.post("/api/operations/manual/<action>")
    def manual_job_start(action):
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Manual test jobs are disabled on this server."), 503
        if (action not in ACTIONS or request.args or not request.is_json
                or request.content_length is None or request.content_length > 256):
            return jsonify(error="Choose one isolated test job."), 400
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"scope", "request_id"} or body["scope"] != "isolated_test":
            return jsonify(error="Choose one isolated test job."), 400
        try:
            return jsonify(**controller.submit(owner="preview-owner", action=action,
                                               request_id=body["request_id"])), 202
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception:
            return jsonify(error="Manual test job could not start. Check Activity before retrying."), 503

    @app.get("/api/operations/manual/<request_id>")
    def manual_job_status(request_id):
        rejected = access()
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Manual test jobs are disabled on this server."), 503
        if request.args:
            return jsonify(error="Manual test status takes no parameters."), 400
        try:
            result = controller.status(owner="preview-owner", request_id=request_id)
        except ValueError:
            return jsonify(error="Manual test job was not found."), 404
        except Exception:
            return jsonify(error="Manual test job status is unavailable."), 503
        return jsonify(**result) if result is not None else (jsonify(error="Manual test job was not found."), 404)
