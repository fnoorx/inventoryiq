"""App repricer controls: schedule mode, pause, reviewed manual Active, rechecks.

Nothing here is constructed by default. A caller injects ``AppRepricer`` with
explicit dependencies: an isolated test reader/DB/fake Sheet for the preview,
or reviewed business dependencies at a separately approved handoff.
"""

from __future__ import annotations

from contextlib import contextmanager
import hmac
import re
import secrets
import threading
import time

from flask import jsonify, request, session
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import select

from services.database_tables import repricer_decisions, repricer_runs
from services.repricer_app import (
    RECHECK_CHOICES, RepricerControls, RequestConflict, StaleControl, confirm_active, recheck_attempt, review_active,
)
from services.repricer_log import COMPLETED, UNRESOLVED_LIVE


REVIEW_SECONDS = 10 * 60
_ID = re.compile(r"[0-9a-f]{32}", re.ASCII)
_LISTING = re.compile(r"[A-Za-z0-9_-]{1,100}", re.ASCII)
_UNIT = re.compile(r"INV-(?:\d{6}|[1-9]\d{6,})", re.ASCII)
SCOPES = frozenset({"isolated_test", "business"})


class Busy(RuntimeError):
    pass


class SchedulerStateHolder:
    """Late binding: the web app starts before the job owner exists."""

    def __init__(self):
        self._runtime = None

    def bind(self, runtime):
        if not callable(getattr(runtime, "state", None)):
            raise ValueError("Bind a job runtime that reports its state.")
        self._runtime = runtime

    def __call__(self):
        if self._runtime is None:
            return {"running": False, "owner": "none", "detail": "No InventoryIQ job owner runs in this process."}
        return self._runtime.state()


def _text(value, limit=120):
    return value[:limit] if isinstance(value, str) else None


class AppRepricer:
    """Owner controls bound to one repricer log, reader, repository and Sheet.

    ``scheduler_state`` returns the actual job-owner state from the running
    process (see ``PreparedProductionJobRuntime.state``); without it the app
    says no scheduler runs here instead of inferring one from saved runs.
    """

    def __init__(self, *, scope, repository, log, reader=None, sheet=None, reader_factory=None,
                 sheet_factory=None, scheduler_state=None, sleep=time.sleep):
        """Business scope uses factories so each action gets a fresh, budgeted
        StockX reader and a current Sheet handle; tests may pass objects."""
        if scope not in SCOPES:
            raise ValueError("Choose isolated_test or business repricer scope.")
        if (reader is None) == (reader_factory is None) or (sheet is None) == (sheet_factory is None):
            raise ValueError("Supply exactly one reader and one Sheet source.")
        if any(item is None for item in (repository, log)):
            raise ValueError("Supply an explicit repository and log.")
        if scheduler_state is not None and not callable(scheduler_state):
            raise ValueError("Scheduler state must be a callable.")
        self.scope = scope
        self.repository, self.log = repository, log
        self._reader_source = reader_factory or (lambda: reader)
        self._sheet_source = sheet_factory or (lambda: sheet)
        self.controls = RepricerControls(log)
        self._scheduler_state = scheduler_state
        self._sleep = sleep
        self._lock = threading.Lock()
        self._signer = URLSafeTimedSerializer(secrets.token_bytes(32), salt="inventoryiq-repricer-active")

    @contextmanager
    def _exclusive(self):
        if not self._lock.acquire(blocking=False):
            raise Busy()
        try:
            yield
        finally:
            self._lock.release()

    def scheduler(self):
        if self._scheduler_state is None:
            return {"running": False, "owner": "none",
                    "detail": "No InventoryIQ job owner runs in this server process."}
        try:
            state = self._scheduler_state()
        except Exception:
            return {"running": False, "owner": "unknown", "detail": "Scheduler state could not be read."}
        return {"running": state.get("running") is True, "owner": _text(state.get("owner"), 40) or "unknown",
                "detail": _text(state.get("detail"), 200),
                "repricer_jobs": [name for name in state.get("enabled_jobs", ())
                                  if name in {"repricer_morning", "repricer_evening"}],
                "next_repricer_at": _text(state.get("next_repricer_at"), 40)}

    def state(self):
        state = self.controls.state()
        return {"scope": self.scope, **state, "schedule_times": ["09:00", "21:00"], "time_zone": "America/Toronto",
                "active_blocked": self.controls.active_block_reason(), "scheduler": self.scheduler()}

    def change(self, *, owner, control, value, expected_version, request_id):
        with self._exclusive():
            return self.controls.change(control, value, expected_version=expected_version,
                                        request_id=request_id, changed_by=owner)

    def review(self, *, owner, request_id):
        with self._exclusive():
            items = review_active(request_id, reader=self._reader_source(), repository=self.repository,
                                  sheet=self._sheet_source(), log=self.log)
            with self.log.engine.connect() as connection:
                preview_status = connection.execute(select(repricer_runs.c.status).where(
                    repricer_runs.c.run_id == request_id,
                    repricer_runs.c.trigger == "app_active_review")).scalar_one_or_none()
            if preview_status != COMPLETED:
                return {"review_run_id": request_id, "decreases": [], "review_token": None,
                        "expires_in_seconds": None, "active_blocked": self.controls.active_block_reason(),
                        "preview_issue": ("The repricer request budget is used for today." if preview_status == "skipped"
                                          else "Couldn’t finish checking prices. Try another preview.")}
            for item in items:
                item.update(self._product_facts(item.get("inventory_id")))
            keys = [[i["listing_id"], i["inventory_id"], i["current_ask"], i["proposed"]] for i in items]
            token = self._signer.dumps({"owner": owner, "review": request_id, "keys": keys}) if keys else None
            return {"review_run_id": request_id, "decreases": items, "review_token": token,
                    "expires_in_seconds": REVIEW_SECONDS if token else None,
                    "active_blocked": self.controls.active_block_reason()}

    def confirm(self, *, owner, request_id, review_token):
        try:
            reviewed = self._signer.loads(review_token, max_age=REVIEW_SECONDS)
        except (BadSignature, SignatureExpired):
            raise PermissionError("Review again before confirming.") from None
        if reviewed.get("owner") != owner:
            raise PermissionError("Review again before confirming.")
        with self._exclusive():
            run_id = confirm_active(request_id, review_run_id=reviewed["review"],
                                    reviewed={tuple(key) for key in reviewed["keys"]},
                                    reader=self._reader_source(), repository=self.repository,
                                    sheet=self._sheet_source(), log=self.log, controls=self.controls,
                                    sleep=self._sleep)
            return self.outcome(run_id)

    def outcome(self, run_id):
        with self.log.engine.connect() as connection:
            run = connection.execute(select(repricer_runs).where(repricer_runs.c.run_id == run_id)).mappings().first()
            rows = connection.execute(select(repricer_decisions).where(
                repricer_decisions.c.run_id == run_id)).mappings().all()
        counts = {name: 0 for name in ("confirmed", "held", "failed", "unresolved", "unattempted")}
        for row in rows:
            if row["action"] != "would_lower" and row["reason"] != "changed_since_review":
                continue
            status = row["live_status"]
            key = ("unresolved" if status in UNRESOLVED_LIVE else status if status in counts
                   else "held" if row["reason"] == "changed_since_review" else "unattempted")
            counts[key] += 1
        return {"run_id": run_id, "status": run["status"] if run else None,
                "note": _text(run["note"], 300) if run else None, "counts": counts}

    def attempts(self):
        with self.log.engine.connect() as connection:
            rows = connection.execute(select(
                repricer_decisions.c.run_id, repricer_decisions.c.listing_id, repricer_decisions.c.inventory_id,
                repricer_decisions.c.current_ask, repricer_decisions.c.proposed, repricer_decisions.c.live_status,
                repricer_decisions.c.live_operation_id, repricer_decisions.c.live_checked_at,
            ).where(repricer_decisions.c.live_status.in_(sorted(UNRESOLVED_LIVE))).order_by(
                repricer_decisions.c.live_checked_at).limit(50)).mappings().all()
        return [{**self._product_facts(row["inventory_id"]), "run_id": row["run_id"], "listing_id": row["listing_id"],
                 "inventory_id": row["inventory_id"] if isinstance(row["inventory_id"], str)
                 and _UNIT.fullmatch(row["inventory_id"]) else None,
                 "current_ask": None if row["current_ask"] is None else f"{row['current_ask']:.2f}",
                 "proposed": None if row["proposed"] is None else f"{row['proposed']:.2f}",
                 "live_status": row["live_status"], "has_operation_id": bool(row["live_operation_id"]),
                 "checked_at": row["live_checked_at"]} for row in rows]

    def _product_facts(self, inventory_id):
        try:
            unit = self.repository.get(inventory_id) if inventory_id else None
            return {name: getattr(unit, name, None) for name in ("product_name", "style_code", "size")} if unit else {}
        except Exception:
            return {}

    def recheck(self, *, run_id, listing_id, accept):
        with self._exclusive():
            return recheck_attempt(run_id, listing_id, reader=self._reader_source(), log=self.log,
                                   accept_observed=accept)


def register_repricer_app(app, *, controller=None, inventory_mode="local_test"):
    if controller is None:
        @app.get("/api/operations/repricer/controls")
        def repricer_controls_disabled():
            return jsonify(enabled=False)
        return
    if not isinstance(controller, AppRepricer):
        raise ValueError("Supply the explicit AppRepricer adapter.")
    if (controller.scope == "business") != (inventory_mode == "business_readonly"):
        raise ValueError("Repricer control scope must match the inventory mode.")

    def owner():
        now = time.time()
        if bool(session.get("business_user")) and session.get("business_until", 0) > now:
            return str(session["business_user"])
        authenticated_at = session.get("authenticated_at")
        if (controller.scope == "isolated_test" and isinstance(authenticated_at, (int, float))
                and 0 <= now - authenticated_at < 12 * 60 * 60):
            return "inventoryiq-isolated-test"
        return None

    def access(writing=False):
        if owner() is None:
            return jsonify(error="Sign in to use repricer controls."), 401
        origin = app.extensions.get("business_auth_origin") or request.host_url.rstrip("/")
        supplied = request.headers.get("Origin")
        if (not request.is_secure or request.headers.get("Sec-Fetch-Site") == "cross-site"
                or request.headers.get("X-Scan-Request") != "1"
                or (writing and supplied != origin) or (supplied is not None and supplied != origin)):
            return jsonify(error="Open repricer controls from Operations on this server."), 403
        if writing:
            expected = session.get("repricer_app_csrf")
            supplied_token = request.headers.get("X-CSRF-Token", "")
            if (not isinstance(expected, str)
                    or not hmac.compare_digest(supplied_token.encode("utf-8"), expected.encode("ascii"))):
                return jsonify(error="Reload Operations before changing the repricer."), 403

    def body(expected, size=4096):
        if (request.args or not request.is_json or request.content_length is None
                or request.content_length > size):
            return None
        data = request.get_json(silent=True)
        return data if isinstance(data, dict) and set(data) == expected else None

    def busy():
        return jsonify(error="The repricer is busy. Check saved reports before retrying."), 409

    @app.get("/api/operations/repricer/controls")
    def repricer_controls_state():
        rejected = access()
        if rejected is not None:
            return rejected
        if request.args:
            return jsonify(error="Controls take no search parameters."), 400
        if "repricer_app_csrf" not in session:
            session["repricer_app_csrf"] = secrets.token_urlsafe(32)
        try:
            return jsonify(enabled=True, csrf_token=session["repricer_app_csrf"], **controller.state(),
                           attempts=controller.attempts())
        except Exception:
            return jsonify(error="Repricer controls are unavailable."), 503

    @app.post("/api/operations/repricer/controls")
    def repricer_controls_change():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        data = body({"request_id", "control", "value", "expected_version"})
        if (data is None or not isinstance(data["request_id"], str) or not _ID.fullmatch(data["request_id"])
                or type(data["expected_version"]) is not int):
            return jsonify(error="Confirm one reviewed control change."), 400
        try:
            return jsonify(**controller.change(owner=owner(), control=data["control"], value=data["value"],
                                               expected_version=data["expected_version"],
                                               request_id=data["request_id"]))
        except Busy:
            return busy()
        except StaleControl:
            return jsonify(error="This control changed since you opened it. Reload and confirm again."), 409
        except RequestConflict:
            return jsonify(error="That request already confirmed a different change."), 409
        except ValueError:
            return jsonify(error="Choose a known schedule mode or pause value."), 400
        except Exception:
            return jsonify(error="The change could not be confirmed. Reload before retrying."), 503

    @app.post("/api/operations/repricer/active/review")
    def repricer_active_review():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        data = body({"request_id"}, 256)
        if data is None or not isinstance(data["request_id"], str) or not _ID.fullmatch(data["request_id"]):
            return jsonify(error="Start one Active review."), 400
        try:
            return jsonify(**controller.review(owner=owner(), request_id=data["request_id"]))
        except Busy:
            return busy()
        except Exception:
            return jsonify(error="The Active review could not finish. No prices changed."), 503

    @app.post("/api/operations/repricer/active/confirm")
    def repricer_active_confirm():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        data = body({"request_id", "review_token"})
        if (data is None or not isinstance(data["request_id"], str) or not _ID.fullmatch(data["request_id"])
                or not isinstance(data["review_token"], str) or len(data["review_token"]) > 3500):
            return jsonify(error="Confirm one reviewed Active run."), 400
        try:
            return jsonify(**controller.confirm(owner=owner(), request_id=data["request_id"],
                                                review_token=data["review_token"]))
        except Busy:
            return busy()
        except PermissionError:
            return jsonify(error="This review expired or changed. Review again before confirming."), 409
        except (RequestConflict, ValueError):
            return jsonify(error="Review again before confirming."), 409
        except Exception:
            return jsonify(error="Active run outcome is uncertain. Check attempts before retrying."), 503

    @app.post("/api/operations/repricer/attempts/recheck")
    def repricer_attempt_recheck():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        data = body({"run_id", "listing_id", "accept"}, 512)
        if (data is None or not isinstance(data["run_id"], str) or not _ID.fullmatch(data["run_id"])
                or not isinstance(data["listing_id"], str) or not _LISTING.fullmatch(data["listing_id"])
                or (data["accept"] is not False and
                    (not isinstance(data["accept"], str) or data["accept"] not in RECHECK_CHOICES))):
            return jsonify(error="Recheck the listing and choose the exact result to record."), 400
        try:
            return jsonify(**controller.recheck(run_id=data["run_id"], listing_id=data["listing_id"],
                                                accept=data["accept"] or None))
        except Busy:
            return busy()
        except ValueError:
            return jsonify(error="That attempt is no longer awaiting review."), 409
        except Exception:
            return jsonify(error="StockX could not be read. Nothing was changed."), 503
