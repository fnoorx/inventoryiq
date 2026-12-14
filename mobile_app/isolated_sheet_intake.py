"""Mirror reviewed phone purchases into an in-memory copied Sales tab only.

No Google client or production database is accepted.  Each call is recoverable
by purchase request and permanent inventory ID; existing rows are never edited.
"""
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path

from sqlalchemy import select, update

from mobile_app.direct_sales import CopiedSalesSheet
from services.database_config import DEFAULT_SQLITE_PATH
from services.database_tables import inventory_units, phone_intake_batches
from services.inventory_repository import utc_now
from services.sheets import resolve_sheet_columns, sheet_write_text


FIELDS = ("inventory_id", "location", "purchase_date", "status", "item_type",
          "style_code", "product_name", "size", "price_paid", "total_cost",
          "receipt_reference")


class IsolatedSheetIntake:
    def __init__(self, *, repository, scope, test_database_path, sheet):
        from services.phone_inventory import PhoneInventoryRepository
        if not isinstance(repository, PhoneInventoryRepository) or scope != "isolated_test":
            raise ValueError("Use a reviewed phone repository in isolated_test scope.")
        path = Path(test_database_path).resolve()
        default = DEFAULT_SQLITE_PATH.resolve()
        engine = repository.engine
        if (engine.dialect.name != "sqlite" or not engine.url.database or engine.url.query
                or engine.url.database == ":memory:" or Path(engine.url.database).resolve() != path
                or not path.is_file() or path == default
                or (default.is_file() and path.samefile(default))):
            raise ValueError("Use an existing separate SQLite test database.")
        if type(sheet) is not CopiedSalesSheet:
            raise ValueError("Use an in-memory copied Sales tab.")
        self.repository, self.sheet = repository, sheet

    @staticmethod
    def _expected(unit):
        result = {}
        for field in FIELDS:
            value = unit[field]
            if field in ("price_paid", "total_cost"):
                try:
                    amount = Decimal(str(value))
                except (InvalidOperation, ValueError):
                    raise ValueError(f"{field} is missing or invalid.") from None
                if not amount.is_finite() or amount <= 0:
                    raise ValueError(f"{field} is missing or invalid.")
                value = format(amount, ".2f")
                if Decimal(value) != amount:
                    raise ValueError(f"{field} has unsupported precision.")
            result[field] = sheet_write_text(field, value)
        return result

    def mirror_purchase(self, request_id):
        """Return per-ID results; retrying the same request cannot append twice."""
        with self.repository.engine.connect() as connection:
            batch = connection.execute(select(phone_intake_batches).where(
                phone_intake_batches.c.request_id == request_id)).mappings().one_or_none()
            if batch is None:
                raise ValueError("Reviewed phone purchase was not found.")
            ids = json.loads(batch["inventory_ids_json"])
            if not ids or len(ids) != len(set(ids)):
                raise ValueError("Purchase inventory IDs are invalid.")
        results = []
        # The lock covers lookup, append, verification and marking the DB.
        with self.sheet._lock:
            for inventory_id in ids:
                unit = self.repository.get(inventory_id)
                if unit is not None and (unit.status.strip().lower() == "deleted" or
                        set(unit.pending_sheet_fields) & {"__delete__", "__restore__"}):
                    results.append({"inventory_id": inventory_id, "state": "needs_review",
                                    "error": "Use the reviewed Delete/Restore action."})
                    continue
                try:
                    results.append(self._mirror_one(inventory_id))
                except Exception as exc:
                    # Even a previously synced unit must not proceed to a
                    # direct sale while its copied row is in conflict.
                    if self.repository.get(inventory_id) is not None:
                        self.repository.mark_sheet_sync_failed(inventory_id, exc)
                    results.append({"inventory_id": inventory_id, "state": "needs_review", "error": str(exc)})
        return results

    def _mirror_one(self, inventory_id):
        engine = self.repository.engine
        with engine.connect() as connection:
            unit = connection.execute(select(inventory_units).where(
                inventory_units.c.inventory_id == inventory_id)).mappings().one_or_none()
        if unit is None:
            raise ValueError("Purchase unit is missing from the database.")
        if unit["identity_hold"] or unit["sheet_pending_fields"]:
            raise ValueError("Unit has an identity hold or pending Sheet changes.")
        expected = self._expected(unit)
        before = self.sheet.get_all_values()
        columns = resolve_sheet_columns(before[0], required=FIELDS)
        id_col = columns["inventory_id"] - 1
        matches = [i for i, row in enumerate(before[1:], 1)
                   if len(row) > id_col and row[id_col].strip().upper() == inventory_id.upper()]
        if len(matches) > 1:
            raise ValueError("Duplicate Inventory ID in copied Sales tab.")
        if matches:
            index = matches[0]
            row = before[index]
            if any(sheet_write_text(field, row[columns[field] - 1] if len(row) >= columns[field] else "") != value
                   for field, value in expected.items()):
                raise ValueError("Existing Inventory ID conflicts with the database.")
        else:
            if unit["sheet_sync_status"] == "synced":
                raise ValueError("Previously synced Inventory ID is missing from copied Sales tab.")
            row = [""] * len(before[0])
            for field, value in expected.items():
                row[columns[field] - 1] = value
            self.sheet.append_copied_row(row)
            index = len(before)
            if self.sheet.get_all_values() != before + [row]:
                raise ValueError("Copied Sales tab changed unexpectedly during append.")
        # Check the full current unit, not only its ID, before recording success.
        with engine.begin() as connection:
            current = connection.execute(select(inventory_units).where(
                inventory_units.c.inventory_id == inventory_id)).mappings().one_or_none()
            if current is None or dict(current) != dict(unit):
                raise ValueError("Database unit changed during copied Sheet append.")
            connection.execute(update(inventory_units).where(
                inventory_units.c.inventory_id == inventory_id).values(
                sheet_row=index + 1, sheet_sync_status="synced", sheet_sync_error=None,
                sheet_synced_at=utc_now(), updated_at=utc_now()))
        return {"inventory_id": inventory_id, "state": "synced", "sheet_row": index + 1}
