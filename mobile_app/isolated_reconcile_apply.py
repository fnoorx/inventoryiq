"""Reviewed Sheet-to-database reconciliation for an isolated SQLite rehearsal only."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
from uuid import uuid4

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import false, insert, select, update

from mobile_app.direct_sales import CopiedSalesSheet, _owner, _uuid4
from mobile_app.reconcile_preview import ISSUES, _value
from services.activity_events import record_activity
from services.database_config import DEFAULT_SQLITE_PATH
from services.database_tables import activity_events, inventory_audit, inventory_units
from services.inventory_reconcile import compute_reconcile
from services.inventory_repository import _unit_from_row, audit_text, to_storage


class IsolatedReconcileApply:
    """Review all changes, then commit the exact reviewed snapshot atomically.

    Whole-tab and whole-table before/after snapshots are kept locally; the audit
    rows and request outcome commit with the changes and serve as an undo record.
    This controller cannot construct or accept a live Sheet or database client.
    """
    def __init__(self, *, engine, scope, test_database_path, sheet):
        path = Path(test_database_path).resolve()
        default = DEFAULT_SQLITE_PATH.resolve()
        if (scope != "isolated_test" or engine.dialect.name != "sqlite"
                or not engine.url.database or engine.url.database == ":memory:"
                or engine.url.query or Path(engine.url.database).resolve() != path
                or not path.is_file() or path == default
                or (default.is_file() and path.samefile(default))
                or type(sheet) is not CopiedSalesSheet):
            raise ValueError("Use an existing separate test database and copied Sales tab.")
        self.engine, self.sheet = engine, sheet
        self.snapshots = path.parent / (path.name + ".reconcile-snapshots")
        self._signer = URLSafeTimedSerializer(secrets.token_bytes(32), salt="test-reconcile")

    @staticmethod
    def _snapshot(connection, sheet):
        rows = [dict(row) for row in connection.execute(
            select(inventory_units).order_by(inventory_units.c.inventory_id)).mappings()]
        return {"sheet": sheet.get_all_values(), "inventory": rows}

    @staticmethod
    def _digest(snapshot):
        return sha256(json.dumps(snapshot, sort_keys=True, default=str,
                                 separators=(",", ":")).encode()).hexdigest()

    @staticmethod
    def _plan(snapshot):
        units = {_unit_from_row(row).inventory_id: _unit_from_row(row)
                 for row in snapshot["inventory"]}
        result, changes = compute_reconcile(snapshot["sheet"], units)
        issues = {name: len(getattr(result, name)) for name in ISSUES}
        issues["floor_override_column_missing"] = int(result.floor_override_column_missing)
        return result, changes, issues

    def review(self, *, owner):
        owner = _owner(owner)
        with self.sheet._lock, self.engine.connect() as connection:
            snapshot = self._snapshot(connection, self.sheet)
        _, changes, issues = self._plan(snapshot)
        entries = [{"inventory_id": inventory_id, "field": change.field,
                    "old_value": _value(change.field, change.old_value),
                    "new_value": _value(change.field, change.new_value)}
                   for inventory_id in sorted(changes) for change in changes[inventory_id]]
        eligible = (bool(entries) and len(entries) <= 200 and not any(issues.values())
                    and all(c["old_value"] != "Unavailable" and c["new_value"] != "Unavailable"
                            for c in entries))
        token = self._signer.dumps({"owner": owner, "digest": self._digest(snapshot)}) if eligible else None
        return {"scope": "isolated_test", "changes": entries, "issue_counts": issues,
                "eligible": eligible, "review_token": token, "expires_in_seconds": 600}

    def confirm(self, *, owner, request_id, review_token):
        owner, request_id = _owner(owner), _uuid4(request_id)
        key = f"reconcile-apply:{request_id}"
        with self.sheet._lock, self.engine.begin() as connection:
            # Acquire SQLite's writer lock before reading the reviewed database.
            connection.execute(update(inventory_units).where(false()).values(updated_at=""))
            prior = connection.execute(select(activity_events).where(
                activity_events.c.event_key == key)).mappings().first()
            if prior is not None:
                if prior["detail"] != f"Owner: {owner}\nSnapshot: {request_id}":
                    raise ValueError("Request ID belongs to another test operation.")
                return {"request_id": request_id, "status": prior["status"]}
            try:
                if not isinstance(review_token, str) or len(review_token) > 1024:
                    raise BadSignature("invalid")
                reviewed = self._signer.loads(review_token, max_age=600)
            except BadSignature:
                raise ValueError("Review the copied snapshots again.") from None
            before = self._snapshot(connection, self.sheet)
            if reviewed != {"owner": owner, "digest": self._digest(before)}:
                raise ValueError("Copied Sheet or inventory changed; review again.")
            _, changes, issues = self._plan(before)
            if not changes or any(issues.values()):
                raise ValueError("Reconcile has no changes or has unresolved issues.")
            self.snapshots.mkdir(exist_ok=True)
            snapshot_file = self.snapshots / f"{request_id}.json"
            now = datetime.now(timezone.utc).isoformat()
            expected = {row["inventory_id"]: dict(row) for row in before["inventory"]}
            for inventory_id, fields in changes.items():
                row = connection.execute(select(inventory_units).where(
                    inventory_units.c.inventory_id == inventory_id)).mappings().one_or_none()
                current = _unit_from_row(row) if row is not None else None
                if current is None or any(getattr(current, c.field) != c.old_value for c in fields):
                    raise ValueError("Inventory changed; review again.")
                values = {c.field: to_storage(c.field, c.new_value) for c in fields}
                values["updated_at"] = now
                connection.execute(update(inventory_units).where(
                    inventory_units.c.inventory_id == inventory_id).values(**values))
                expected[inventory_id].update(values)
                connection.execute(insert(inventory_audit), [{
                    "audit_id": uuid4().hex, "inventory_id": inventory_id,
                    "field": c.field, "old_value": audit_text(c.old_value),
                    "new_value": audit_text(c.new_value), "source": "sheet_test_reconcile",
                    "changed_at": now} for c in fields])
            after = self._snapshot(connection, self.sheet)
            if (after["sheet"] != before["sheet"] or
                    after["inventory"] != [expected[row["inventory_id"]] for row in before["inventory"]]):
                raise ValueError("Unexpected whole-tab or whole-table difference; no changes saved.")
            _, remaining, remaining_issues = self._plan(after)
            if remaining or any(remaining_issues.values()):
                raise ValueError("Second reconcile was not a clean no-op; no changes saved.")
            # An exclusive file prevents overwriting an earlier undo record. A
            # failed transaction may leave an uncommitted snapshot for review.
            with snapshot_file.open("x", encoding="utf-8") as output:
                json.dump({"before": before, "after": after}, output, default=str, ensure_ascii=False)
                output.flush()
                os.fsync(output.fileno())
            record_activity(connection, event_key=key, kind="manual.test_reconcile",
                status="succeeded", severity="info", title="Test reconcile applied",
                summary=f"Reconciled {len(changes)} test inventory units; second preview was clear.",
                detail=f"Owner: {owner}\nSnapshot: {request_id}", action_url="/reconcile")
        return {"request_id": request_id, "status": "succeeded", "changed_units": len(changes),
                "second_preview_noop": True}

    def status(self, *, owner, request_id):
        owner, request_id = _owner(owner), _uuid4(request_id)
        with self.engine.connect() as connection:
            event = connection.execute(select(activity_events).where(
                activity_events.c.event_key == f"reconcile-apply:{request_id}")).mappings().first()
        if event is None or event["detail"] != f"Owner: {owner}\nSnapshot: {request_id}":
            return None
        return {"request_id": request_id, "status": event["status"]}


def register_reconcile_apply(app, *, controller=None, inventory_mode="local_test"):
    """Register only an explicitly injected isolated controller; business stays disabled."""
    import hmac
    import time
    from flask import jsonify, request, session

    if controller is not None and (inventory_mode != "local_test" or type(controller) is not IsolatedReconcileApply):
        raise ValueError("Reconcile apply requires an explicit isolated test controller.")

    def access(*, writing=False):
        authenticated = session.get("authenticated_at")
        if type(authenticated) not in {int, float} or not 0 <= time.time() - authenticated < 12 * 60 * 60:
            return jsonify(error="Sign in to the isolated preview."), 401
        origin, supplied = request.host_url.rstrip("/"), request.headers.get("Origin")
        if (not request.is_secure or request.headers.get("X-Scan-Request") != "1"
                or request.headers.get("Sec-Fetch-Site") == "cross-site"
                or (writing and supplied != origin) or (supplied is not None and supplied != origin)):
            return jsonify(error="Open test reconcile from this app."), 403
        if writing:
            expected = session.get("reconcile_apply_csrf")
            provided = request.headers.get("X-CSRF-Token", "")
            if (not isinstance(expected, str) or not hmac.compare_digest(
                    provided.encode("utf-8"), expected.encode("ascii"))):
                return jsonify(error="Reload test reconcile before review."), 403

    @app.get("/api/operations/reconcile-apply/config")
    def reconcile_apply_config():
        denied = access()
        if denied is not None:
            return denied
        if request.args:
            return jsonify(error="Configuration takes no parameters."), 400
        if controller is None or inventory_mode != "local_test":
            return jsonify(enabled=False)
        if "reconcile_apply_csrf" not in session:
            session["reconcile_apply_csrf"] = secrets.token_urlsafe(32)
        return jsonify(enabled=True, scope="isolated_test", csrf_token=session["reconcile_apply_csrf"])

    @app.post("/api/operations/reconcile-apply/review")
    def reconcile_apply_review():
        denied = access(writing=True)
        if denied is not None:
            return denied
        if controller is None or inventory_mode != "local_test":
            return jsonify(error="Test reconcile apply is disabled."), 503
        if request.args or request.content_length is None or request.content_length > 100 or not request.is_json:
            return jsonify(error="Review the test copies."), 400
        if request.get_json(silent=True) != {"scope": "isolated_test"}:
            return jsonify(error="Review the test copies."), 400
        try:
            return jsonify(**controller.review(owner="preview-owner"))
        except Exception:
            return jsonify(error="Test reconcile review is unavailable."), 503

    @app.post("/api/operations/reconcile-apply/confirm")
    def reconcile_apply_confirm():
        denied = access(writing=True)
        if denied is not None:
            return denied
        if controller is None or inventory_mode != "local_test":
            return jsonify(error="Test reconcile apply is disabled."), 503
        if request.args or request.content_length is None or request.content_length > 1500 or not request.is_json:
            return jsonify(error="Confirm a reviewed test reconcile."), 400
        body = request.get_json(silent=True)
        if (not isinstance(body, dict) or set(body) != {"scope", "request_id", "review_token"}
                or body["scope"] != "isolated_test"):
            return jsonify(error="Confirm a reviewed test reconcile."), 400
        try:
            return jsonify(**controller.confirm(owner="preview-owner", request_id=body["request_id"],
                                                review_token=body["review_token"]))
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error="Test reconcile outcome is uncertain. Check the request status."), 503

    @app.get("/api/operations/reconcile-apply/<request_id>")
    def reconcile_apply_status(request_id):
        denied = access()
        if denied is not None:
            return denied
        if controller is None or inventory_mode != "local_test":
            return jsonify(error="Test reconcile apply is disabled."), 503
        if request.args:
            return jsonify(error="Status takes no parameters."), 400
        try:
            result = controller.status(owner="preview-owner", request_id=request_id)
        except ValueError:
            return jsonify(error="Test reconcile request was not found."), 404
        except Exception:
            return jsonify(error="Test reconcile status is unavailable."), 503
        return jsonify(**result) if result is not None else (jsonify(error="Test reconcile request was not found."), 404)
