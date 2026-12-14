"""Reviewed physical receipt for one unit in a separate database only."""
from hashlib import sha256
from decimal import Decimal, InvalidOperation
import json
import secrets
import threading
from uuid import uuid4

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import select, update

from mobile_app.direct_sales import _owner, _uuid4
from mobile_app.isolated_sheet_intake import FIELDS, IsolatedSheetIntake
from services.activity_events import record_activity
from mobile_app.workflow_storage import begin_workflow_write, validate_copied_workflow_sheet, validate_workflow_storage
from services.database_tables import activity_events, inventory_audit, inventory_units
from services.inventory_repository import is_valid_inventory_id, utc_now
from services.inventory_service import parse_sheet_date, parse_sheet_money
from services.sheets import column_letter, resolve_sheet_columns

REVIEW_SECONDS = 600


class CopiedTabChanged(RuntimeError):
    pass


def _digest(row):
    return sha256(json.dumps(dict(row), sort_keys=True, default=str,
                             separators=(",", ":")).encode()).hexdigest()


def _id(value):
    if not is_valid_inventory_id(value):
        raise ValueError("Use an exact permanent inventory ID.")
    return value


def _sheet_columns(rows, unit):
    columns = resolve_sheet_columns(rows[0], required=tuple(field for field in FIELDS if field != "receipt_reference"))
    if "receipt_reference" not in columns and str(unit["receipt_reference"] or "").strip():
        raise ValueError("Sheet is missing the nonblank receipt reference column.")
    return columns


def _row_matches(row, columns, expected, *, retry=False):
    for field, value in expected.items():
        if field not in columns:  # Only an empty receipt reference can be absent.
            continue
        shown = row[columns[field] - 1] if len(row) >= columns[field] else ""
        if field == "status" and retry:
            matches = shown in ("Pending", "Inventory")
        elif field in ("price_paid", "total_cost"):
            try:
                matches = parse_sheet_money(shown) == Decimal(value)
            except (ValueError, InvalidOperation):
                matches = False
        elif field == "purchase_date":
            parsed = parse_sheet_date(value)
            matches = parsed is not None and parse_sheet_date(shown) == parsed
        else:
            matches = shown == value
        if not matches:
            return False
    return True


class IsolatedReceiving:
    def __init__(self, *, engine, scope, test_database_path, sheet):
        validate_workflow_storage(engine, scope, test_database_path)
        validate_copied_workflow_sheet(sheet, scope)
        self.engine, self.sheet, self.scope = engine, sheet, scope
        self._signer = URLSafeTimedSerializer(secrets.token_bytes(32), salt="isolated-receiving")
        self._lock = threading.RLock()

    @staticmethod
    def _unit(connection, inventory_id):
        return connection.execute(select(inventory_units).where(
            inventory_units.c.inventory_id == inventory_id)).mappings().one_or_none()

    @staticmethod
    def _eligible(unit):
        return (unit is not None and unit["status"] == "Pending" and not unit["identity_hold"]
                and unit["sheet_sync_status"] == "synced" and not unit["sheet_pending_fields"])

    def review(self, *, owner, inventory_id):
        owner, inventory_id = _owner(owner), _id(inventory_id)
        with self.engine.connect() as connection:
            unit = self._unit(connection, inventory_id)
        if not self._eligible(unit):
            raise ValueError("This unit is not eligible for physical receipt.")
        values = IsolatedSheetIntake._expected(unit)
        token = self._signer.dumps({"owner": owner, "inventory_id": inventory_id,
                                    "unit": _digest(unit)})
        return {"scope": self.scope, "inventory_id": inventory_id, "unit": values,
                "review_token": token, "expires_in_seconds": REVIEW_SECONDS}

    def get_by_request_id(self, *, owner, request_id):
        owner, request_id = _owner(owner), _uuid4(request_id)
        with self.engine.connect() as connection:
            rows = connection.execute(select(activity_events.c.event_key, activity_events.c.detail,
                activity_events.c.status).where(activity_events.c.event_key.in_(
                (f"receiving:{request_id}:saved", f"receiving:{request_id}:mirror")))).all()
        found = {row.event_key: row for row in rows}
        saved = found.get(f"receiving:{request_id}:saved")
        if saved is None:
            return None
        data = json.loads(saved.detail)
        if data["owner"] != owner:
            return None
        mirror = found.get(f"receiving:{request_id}:mirror")
        return {"request_id": request_id, "inventory_id": data["inventory_id"],
                "status": "Inventory", "mirror_state": "synced" if mirror and mirror.status == "succeeded" else "needs_review"}

    def confirm(self, *, owner, inventory_id, request_id, review_token, physical_possession):
        owner, inventory_id, request_id = _owner(owner), _id(inventory_id), _uuid4(request_id)
        if physical_possession is not True:
            raise ValueError("Confirm physical possession of this pair.")
        with self._lock, self.sheet._lock:
            with self.engine.connect() as connection:
                begin_workflow_write(connection)
                try:
                    prior = connection.execute(select(activity_events.c.detail).where(
                        activity_events.c.event_key == f"receiving:{request_id}:saved")).scalar_one_or_none()
                    if prior is not None:
                        saved = json.loads(prior)
                        if saved != {"owner": owner, "inventory_id": inventory_id}:
                            raise ValueError("This request ID belongs to another receipt.")
                        connection.rollback()
                        return self.get_by_request_id(owner=owner, request_id=request_id)
                    try:
                        if not isinstance(review_token, str) or len(review_token) > 1600:
                            raise BadSignature("invalid")
                        reviewed = self._signer.loads(review_token, max_age=REVIEW_SECONDS)
                    except (BadSignature, SignatureExpired):
                        raise ValueError("Review this unit again before receiving.") from None
                    unit = self._unit(connection, inventory_id)
                    if (not isinstance(reviewed, dict) or reviewed.get("owner") != owner
                            or reviewed.get("inventory_id") != inventory_id or not self._eligible(unit)
                            or reviewed.get("unit") != _digest(unit)):
                        raise ValueError("The unit changed. Review it again.")
                    _sheet_columns(self.sheet.get_all_values(), unit)
                    now = utc_now()
                    connection.execute(update(inventory_units).where(
                        inventory_units.c.inventory_id == inventory_id).values(status="Inventory",
                        sheet_pending_fields="status", updated_at=now))
                    connection.execute(inventory_audit.insert().values(audit_id=uuid4().hex,
                        inventory_id=inventory_id, field="status", old_value="Pending", new_value="Inventory",
                        source="app_receiving", changed_at=now))
                    record_activity(connection, event_key=f"receiving:{request_id}:saved", kind="inventory.received",
                        status="completed", severity="info", title="Pair received",
                        summary=f"Physical possession confirmed for {inventory_id}.",
                        detail=json.dumps({"owner": owner, "inventory_id": inventory_id}, sort_keys=True),
                        action_url=f"/stock/{inventory_id}")
                    connection.commit()
                except Exception:
                    connection.rollback()
                    raise
            try:
                self._mirror(inventory_id, unit)
                state = "succeeded"
            except Exception as exc:
                state = "needs_review"
                if isinstance(exc, CopiedTabChanged):
                    self._hold_reconciliation(inventory_id, request_id)
            with self.engine.begin() as connection:
                begin_workflow_write(connection)
                record_activity(connection, event_key=f"receiving:{request_id}:mirror", kind="inventory.received",
                    status=state, severity="info" if state == "succeeded" else "warning",
                    title="Receipt Sheet result", summary=f"Sheet receipt for {inventory_id}: {state}.",
                    action_url=f"/stock/{inventory_id}")
            return self.get_by_request_id(owner=owner, request_id=request_id)

    def _mirror(self, inventory_id, old_unit):
        with self.sheet._lock:
            with self.engine.connect() as connection:
                current = self._unit(connection, inventory_id)
            if (current is None or current["status"] != "Inventory"
                    or current["sheet_pending_fields"] != "status"):
                raise ValueError("Unit changed before Sheet update.")
            for field in FIELDS:
                if field != "status" and current[field] != old_unit[field]:
                    raise ValueError("Unit changed before Sheet update.")
            before = self.sheet.get_all_values()
            columns = _sheet_columns(before, old_unit)
            id_col = columns["inventory_id"] - 1
            matches = [i for i, row in enumerate(before[1:], 1)
                if len(row) > id_col and row[id_col].strip().upper() == inventory_id]
            if len(matches) != 1:
                raise ValueError("Sheet ID missing or duplicated.")
            index = matches[0]
            row = before[index]
            expected = IsolatedSheetIntake._expected(old_unit)
            if not _row_matches(row, columns, expected):
                raise ValueError("Sheet row changed since intake.")
            after = [r[:] for r in before]
            after[index][columns["status"] - 1] = "Inventory"
            try:
                self.sheet.batch_update([{"range": f"{column_letter(columns['status'])}{index + 1}",
                                          "values": [["Inventory"]]}], value_input_option="USER_ENTERED")
            except Exception as exc:
                if self.sheet.get_all_values() not in (before, after):
                    raise CopiedTabChanged("Sheet changed unexpectedly.") from exc
                raise
            if self.sheet.get_all_values() != after:
                raise CopiedTabChanged("Sheet changed unexpectedly.")
            with self.engine.begin() as connection:
                begin_workflow_write(connection)
                latest = self._unit(connection, inventory_id)
                if latest is None or _digest(latest) != _digest(current):
                    raise ValueError("Unit changed during Sheet update.")
                changed = connection.execute(update(inventory_units).where(
                    inventory_units.c.inventory_id == inventory_id,
                    inventory_units.c.status == "Inventory",
                    inventory_units.c.sheet_pending_fields == "status").values(
                    sheet_pending_fields=None, sheet_sync_status="synced", sheet_sync_error=None,
                    sheet_synced_at=utc_now(), updated_at=utc_now()))
                if changed.rowcount != 1:
                    raise ValueError("Unit changed during Sheet update.")

    @staticmethod
    def _pending(unit):
        return {field.strip() for field in (unit["sheet_pending_fields"] or "").split(",") if field.strip()}

    @staticmethod
    def _has_receipt(connection, inventory_id):
        details = connection.execute(select(activity_events.c.detail).where(
            activity_events.c.event_key.like("receiving:%:saved"),
            activity_events.c.kind == "inventory.received")).scalars()
        for detail in details:
            try:
                if json.loads(detail).get("inventory_id") == inventory_id:
                    return True
            except (TypeError, ValueError, AttributeError):
                continue
        return False

    @staticmethod
    def _has_reconciliation_hold(connection, inventory_id):
        return connection.execute(select(activity_events.c.id).where(
            activity_events.c.kind == "inventory.received_reconciliation",
            activity_events.c.detail == inventory_id)).first() is not None

    def _hold_reconciliation(self, inventory_id, request_id):
        with self.engine.begin() as connection:
            begin_workflow_write(connection)
            record_activity(connection, event_key=f"receiving-reconciliation:{request_id}",
                kind="inventory.received_reconciliation", status="needs_review", severity="warning",
                title="Test Sheet needs reconciliation", detail=inventory_id,
                summary=f"Unexpected Sheet changes while receiving {inventory_id}.",
                action_url=f"/stock/{inventory_id}")

    def review_sheet_retry(self, *, owner, inventory_id):
        owner, inventory_id = _owner(owner), _id(inventory_id)
        with self.sheet._lock:
            rows = self.sheet.get_all_values()
            with self.engine.connect() as connection:
                unit = self._unit(connection, inventory_id)
                has_receipt = self._has_receipt(connection, inventory_id)
                held = self._has_reconciliation_hold(connection, inventory_id)
            if (unit is None or unit["status"] != "Inventory" or unit["identity_hold"]
                    or "status" not in self._pending(unit) or not has_receipt or held):
                raise ValueError("This unit has no eligible receipt status pending.")
            self._retry_target(rows, unit)
            token = self._signer.dumps({"owner": owner, "inventory_id": inventory_id,
                "unit": _digest(unit), "sheet": _digest({"rows": rows})})
            return {"scope": self.scope, "inventory_id": inventory_id,
                    "unit": IsolatedSheetIntake._expected(unit), "review_token": token,
                    "expires_in_seconds": REVIEW_SECONDS}

    @staticmethod
    def _retry_target(rows, unit):
        columns = _sheet_columns(rows, unit)
        id_col = columns["inventory_id"] - 1
        matches = [i for i, row in enumerate(rows[1:], 1)
            if len(row) > id_col and row[id_col].strip().upper() == unit["inventory_id"]]
        if len(matches) != 1:
            raise ValueError("Sheet ID missing or duplicated.")
        index = matches[0]
        row = rows[index]
        expected = IsolatedSheetIntake._expected(unit)
        if not _row_matches(row, columns, expected, retry=True):
            raise ValueError("Sheet row conflicts with unit.")
        return index, columns

    def get_sheet_retry_by_request_id(self, *, owner, request_id):
        owner, request_id = _owner(owner), _uuid4(request_id)
        with self.engine.connect() as connection:
            rows = connection.execute(select(activity_events.c.event_key, activity_events.c.detail,
                activity_events.c.status).where(activity_events.c.event_key.in_(
                (f"receiving-retry:{request_id}:started", f"receiving-retry:{request_id}:result")))).all()
        found = {row.event_key: row for row in rows}
        started = found.get(f"receiving-retry:{request_id}:started")
        if started is None:
            return None
        data = json.loads(started.detail)
        if data["owner"] != owner:
            return None
        result = found.get(f"receiving-retry:{request_id}:result")
        return {"request_id": request_id, "inventory_id": data["inventory_id"],
                "completed": result is not None,
                "mirror_state": "synced" if result and result.status == "succeeded" else "needs_review"}

    def confirm_sheet_retry(self, *, owner, inventory_id, request_id, review_token):
        owner, inventory_id, request_id = _owner(owner), _id(inventory_id), _uuid4(request_id)
        with self._lock, self.sheet._lock:
            with self.engine.connect() as connection:
                begin_workflow_write(connection)
                try:
                    prior = connection.execute(select(activity_events.c.detail).where(
                        activity_events.c.event_key == f"receiving-retry:{request_id}:started")).scalar_one_or_none()
                    if prior is not None:
                        if json.loads(prior) != {"owner": owner, "inventory_id": inventory_id}:
                            raise ValueError("This request ID belongs to another retry.")
                        connection.rollback()
                        return self.get_sheet_retry_by_request_id(owner=owner, request_id=request_id)
                    try:
                        if not isinstance(review_token, str) or len(review_token) > 1600:
                            raise BadSignature("invalid")
                        reviewed = self._signer.loads(review_token, max_age=REVIEW_SECONDS)
                    except (BadSignature, SignatureExpired):
                        raise ValueError("Review this retry again.") from None
                    unit = self._unit(connection, inventory_id)
                    before = self.sheet.get_all_values()
                    if (not isinstance(reviewed, dict) or reviewed.get("owner") != owner
                            or reviewed.get("inventory_id") != inventory_id or unit is None
                            or unit["identity_hold"] or unit["status"] != "Inventory"
                            or "status" not in self._pending(unit)
                            or not self._has_receipt(connection, inventory_id)
                            or self._has_reconciliation_hold(connection, inventory_id)
                            or reviewed.get("unit") != _digest(unit)
                            or reviewed.get("sheet") != _digest({"rows": before})):
                        raise ValueError("The unit or Sheet changed. Review again.")
                    index, columns = self._retry_target(before, unit)
                    record_activity(connection, event_key=f"receiving-retry:{request_id}:started",
                        kind="inventory.received", status="started", severity="info",
                        title="Receipt Sheet retry started", summary=f"Sheet retry for {inventory_id}.",
                        detail=json.dumps({"owner": owner, "inventory_id": inventory_id}, sort_keys=True),
                        action_url=f"/stock/{inventory_id}")
                    connection.commit()
                except Exception:
                    connection.rollback()
                    raise
            state = "needs_review"
            try:
                after = [row[:] for row in before]
                status_index = columns["status"] - 1
                if after[index][status_index] == "Pending":
                    self.sheet.batch_update([{"range": f"{column_letter(columns['status'])}{index + 1}",
                        "values": [["Inventory"]]}], value_input_option="USER_ENTERED")
                    after[index][status_index] = "Inventory"
                if self.sheet.get_all_values() != after:
                    raise CopiedTabChanged("Sheet changed during retry.")
                with self.engine.begin() as connection:
                    begin_workflow_write(connection)
                    latest = self._unit(connection, inventory_id)
                    if latest is None or _digest(latest) != _digest(unit):
                        raise ValueError("Unit changed during retry.")
                    remaining = self._pending(unit) - {"status"}
                    connection.execute(update(inventory_units).where(
                        inventory_units.c.inventory_id == inventory_id).values(
                        sheet_pending_fields=",".join(sorted(remaining)) or None,
                        updated_at=utc_now()))
                state = "succeeded"
            except Exception as exc:
                if isinstance(exc, CopiedTabChanged) or self.sheet.get_all_values() not in (before, after):
                    self._hold_reconciliation(inventory_id, request_id)
            with self.engine.begin() as connection:
                begin_workflow_write(connection)
                record_activity(connection, event_key=f"receiving-retry:{request_id}:result",
                    kind="inventory.received", status=state,
                    severity="info" if state == "succeeded" else "warning",
                    title="Receipt Sheet retry result", summary=f"Sheet retry for {inventory_id}: {state}.",
                    action_url=f"/stock/{inventory_id}")
            return self.get_sheet_retry_by_request_id(owner=owner, request_id=request_id)
