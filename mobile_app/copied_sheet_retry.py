"""ID-scoped Sheet retry with materialized copied-tab review and verification."""
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
from pathlib import Path

from sqlalchemy import false, select, update

from mobile_app.direct_sales import CopiedSalesSheet
from mobile_app.isolated_sheet_intake import FIELDS, IsolatedSheetIntake
from mobile_app.inventory_edits import FIELDS as EDIT_FIELDS, pending_sheet_before
from services.database_config import DEFAULT_SQLITE_PATH
from services.database_tables import inventory_units
from services.inventory_repository import is_valid_inventory_id, split_fields
from services.inventory_service import InventoryRetryResult
from services.sheets import column_letter, resolve_sheet_columns, sheet_write_text
from services.sheet_unit_writer import shows_value

CENT = Decimal("0.01")
MONEY_CELLS = frozenset({"price_paid", "total_cost", "floor_override", "payout"})
# Columns that usually hold Sheet formulas (copied as "=..." text).
FORMULA_CELLS = frozenset({"total_cost", "profit"})


class CopiedSheetRetry:
    """Callable only for explicitly signed, fresh copied-Sheet reviews.

    The app controller uses review_snapshot/run_reviewed; direct invocation is
    refused so a fixture cannot accidentally bypass the operator's review.
    """
    def __init__(self, *, engine, scope, test_database_path, sheet):
        path = Path(test_database_path).resolve()
        default = DEFAULT_SQLITE_PATH.resolve()
        if (scope != "isolated_test" or engine.dialect.name != "sqlite"
                or not engine.url.database or engine.url.query
                or engine.url.database == ":memory:"
                or Path(engine.url.database).resolve() != path or not path.is_file()
                or path == default or (default.is_file() and path.samefile(default))
                or type(sheet) is not CopiedSalesSheet):
            raise ValueError("Use an existing separate test database and copied Sales tab.")
        self.engine, self.sheet = engine, sheet
        self.snapshots = path.parent / (path.name + ".manual-snapshots")

    def __call__(self, inventory_id):
        raise ValueError("The copied retry requires a signed current Sheet review.")

    def _plan(self, connection, inventory_id):
        if not is_valid_inventory_id(inventory_id):
            raise ValueError("Use an exact permanent inventory ID.")
        units = [dict(row) for row in connection.execute(select(inventory_units).order_by(
            inventory_units.c.inventory_id)).mappings()]
        unit = next((row for row in units if row["inventory_id"] == inventory_id), None)
        if unit is not None and (unit["status"].strip().lower() == "deleted" or
                set(split_fields(unit["sheet_pending_fields"])) & {"__delete__", "__restore__"}):
            raise ValueError("Use the reviewed Delete/Restore retry for this unit.")
        if (unit is None or unit["identity_hold"]
                or unit["sheet_sync_status"] not in {"pending", "retry_pending"}):
            raise ValueError("Test unit is not eligible for a copied Sheet retry.")
        before = self.sheet.get_all_values()
        expected = [row[:] for row in before]
        columns = resolve_sheet_columns(before[0], required=FIELDS)
        ids = [row[columns["inventory_id"] - 1] if len(row) >= columns["inventory_id"] else ""
               for row in before[1:]]
        normalized_ids = [value.strip().upper() for value in ids]
        if normalized_ids.count(inventory_id) != ids.count(inventory_id):
            raise ValueError("Copied inventory ID format needs review.")
        if ids.count(inventory_id) > 1:
            raise ValueError("Inventory ID appears more than once in the copied tab.")
        pending = split_fields(unit["sheet_pending_fields"])
        if pending:
            edit_before = pending_sheet_before(connection, inventory_id)
            # Match existing bot fields explicitly; never guess an unknown field.
            allowed = {"status", "sale_date", "platform", "payout",
                       "stockx_listing_id", "order_number", "min_ask"}
            if edit_before is not None:
                allowed |= EDIT_FIELDS
            if (not set(pending) <= allowed
                    or ids.count(inventory_id) != 1):
                raise ValueError("Pending fields or copied row need review.")
            columns = resolve_sheet_columns(before[0], required=(*FIELDS, *pending))
            index = ids.index(inventory_id) + 1
            row = expected[index]
            baseline = edit_before if edit_before is not None else unit
            checked_fields = set(FIELDS) | set(pending) if edit_before is not None else {"style_code", "size", "product_name"}
            def shown(field):
                return row[columns[field] - 1] if field in columns and len(row) >= columns[field] else ""
            def formula(field):
                return field in FORMULA_CELLS and shown(field).startswith("=")
            def matches(values):
                # A formula cell's computed value is not in the copy; it is kept.
                return all(formula(field) or shows_value(
                    "payout" if field in MONEY_CELLS else field, shown(field), values[field]
                ) for field in checked_fields)
            # A successful copied-file replace can precede a lost reply/DB
            # rollback. A fresh signed review may recognize the complete new
            # row; never accept a mixture of its old and new fields.
            if not matches(baseline) and not (edit_before is not None and matches(unit)):
                raise ValueError("Copied row conflicts with the reviewed inventory values.")
            values = {field: sheet_write_text(field, unit[field]) for field in pending}
            for field in set(pending) & MONEY_CELLS:
                if unit[field] is not None:
                    values[field] = format(Decimal(str(unit[field])), ".2f")
            if edit_before is not None and formula("total_cost"):
                # Keep the standard 13% formula while it shows the DB cost;
                # otherwise this ID's row gets the exact value, as at intake,
                # so a later reconcile cannot revert the corrected cost.
                total = Decimal(str(unit["total_cost"])).quantize(CENT)
                standard = (Decimal(str(unit["price_paid"])) * Decimal("1.13")).quantize(CENT, ROUND_HALF_UP)
                if total == standard:
                    values.pop("total_cost", None)
                elif {"total_cost", "price_paid"} & set(pending):
                    values["total_cost"] = format(total, ".2f")
            if (edit_before is not None and "profit" in columns and shown("profit").strip() and not formula("profit")
                    and {"total_cost", "price_paid", "payout", "status"} & set(pending)):
                # A manual Profit value is rewritten for this ID only; an
                # unknown payout leaves it blank, never 0.
                payout = unit["payout"]
                values["profit"] = ("" if payout is None else
                    format(Decimal(str(payout)).quantize(CENT) - Decimal(str(unit["total_cost"])).quantize(CENT), ".2f"))
            for field, value in values.items():
                column = columns[field] - 1
                while len(row) <= column:
                    row.append("")
                row[column] = value
        else:
            values = IsolatedSheetIntake._expected(unit)
            if inventory_id in ids:
                index = ids.index(inventory_id) + 1
                row = before[index]
                if any(sheet_write_text(field, row[columns[field] - 1] if len(row) >= columns[field] else "") != value
                       for field, value in values.items()):
                    raise ValueError("Existing copied inventory ID conflicts with the database.")
            else:
                row = [""] * len(before[0])
                for field, value in values.items():
                    row[columns[field] - 1] = value
                expected.append(row)
                index = len(before)
        snapshot = {"inventory": units, "sheet": before}
        digest = sha256(json.dumps(snapshot, sort_keys=True, default=str).encode()).hexdigest()
        return snapshot, expected, index, digest

    def review_snapshot(self, inventory_id, *, connection=None):
        if connection is not None:
            with self.sheet._lock:
                return self._plan(connection, inventory_id)[3]
        with self.sheet._lock, self.engine.connect() as connection:
            return self._plan(connection, inventory_id)[3]

    def review_plan(self, inventory_id):
        with self.sheet._lock, self.engine.connect() as connection:
            snapshot, expected, index, digest = self._plan(connection, inventory_id)
            before = snapshot["sheet"]
            columns = resolve_sheet_columns(before[0], required=FIELDS)
            old = before[index] if index < len(before) else []
            new = expected[index]
            changes = [{"field": field,
                        "old_value": old[column - 1] if len(old) >= column else None,
                        "new_value": new[column - 1] if len(new) >= column else ""}
                       for field, column in columns.items()
                       if (old[column - 1] if len(old) >= column else "") != (
                           new[column - 1] if len(new) >= column else "")]
            return digest, changes

    def run_reviewed(self, inventory_id, expected_digest, request_id):
        from uuid import UUID
        if UUID(request_id).hex != request_id:
            raise ValueError("Use an app request UUID.")
        with self.sheet._lock, self.engine.begin() as connection:
            connection.execute(update(inventory_units).where(false()).values(updated_at=""))
            snapshot, expected, index, digest = self._plan(connection, inventory_id)
            if digest != expected_digest:
                raise ValueError("Copied Sheet or inventory changed. Review again.")
            self.snapshots.mkdir(exist_ok=True)
            with (self.snapshots / f"{request_id}-retry-before.json").open("x", encoding="utf-8") as output:
                json.dump(snapshot, output, default=str)
            before = snapshot["sheet"]
            updates = []
            for row_index, (old, new) in enumerate(zip(before, expected), 1):
                for column, value in enumerate(new, 1):
                    if column > len(old) or value != old[column - 1]:
                        updates.append({"range": f"{column_letter(column)}{row_index}", "values": [[value]]})
            if len(expected) > len(before):
                self.sheet.append_copied_row(expected[-1])
            elif updates:
                self.sheet.batch_update(updates, value_input_option="USER_ENTERED")
            after = self.sheet.get_all_values()
            if after != expected:
                raise ValueError("Unexpected changes in the whole copied Sheet tab.")
            now = datetime.now(timezone.utc).isoformat()
            connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == inventory_id).values(
                sheet_sync_status="synced", sheet_pending_fields=None, sheet_sync_error=None,
                sheet_row=index + 1, sheet_synced_at=now, updated_at=now))
            final_units = [dict(row) for row in connection.execute(select(inventory_units).order_by(
                inventory_units.c.inventory_id)).mappings()]
            intended = [dict(row) for row in snapshot["inventory"]]
            for row in intended:
                if row["inventory_id"] == inventory_id:
                    row.update(sheet_sync_status="synced", sheet_pending_fields=None, sheet_sync_error=None,
                               sheet_row=index + 1, sheet_synced_at=now, updated_at=now)
            if final_units != intended:
                raise ValueError("Unexpected changes in the whole inventory table.")
            with (self.snapshots / f"{request_id}-retry-after.json").open("x", encoding="utf-8") as output:
                json.dump({"inventory": final_units, "sheet": after}, output, default=str)
        return [InventoryRetryResult(inventory_id=inventory_id, sheet_synced=True, sheet_row=index + 1)]
