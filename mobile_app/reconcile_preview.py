"""Read-only reconciliation of explicitly supplied, isolated test snapshots.

No default repository, credentials, Sheet client or apply callback is accepted.
Snapshot construction belongs to the local fixture owner, never a web request.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
import re
import time


MAX_ROWS = 20_000
MAX_DIFF = 200
ISSUES = (
    "blocked", "blank_text_cells", "unreadable_cells", "pending_skipped", "missing_ids",
    "malformed_ids", "duplicate_ids", "unknown_ids", "missing_from_sheet", "missing_cost_units",
    "different_shoe", "identity_held", "conflicts",
)
FIELDS = frozenset({
    "status", "style_code", "product_name", "size", "location", "item_type", "purchase_date",
    "sale_date", "platform", "payout", "price_paid", "total_cost", "floor_override",
    "identity_hold", "repricer_blocked", "repricer_block_reason",
})


def _valid_id(value):
    return (isinstance(value, str) and len(value) <= 100
            and re.fullmatch(r"INV-(?:[0-9]{6}|[1-9][0-9]{6,})", value)
            and int(value[4:]) > 0)


@dataclass(frozen=True)
class CopiedSheetSnapshot:
    rows: tuple

    def __post_init__(self):
        if not isinstance(self.rows, (list, tuple)) or not 1 <= len(self.rows) <= MAX_ROWS:
            raise ValueError("Supply one bounded fake or copied Sheet snapshot.")
        rows = []
        for row in self.rows:
            if (not isinstance(row, (list, tuple)) or len(row) > 100
                    or any(not isinstance(cell, str) or len(cell) > 4096 for cell in row)):
                raise ValueError("Sheet snapshot cells must be bounded text values.")
            rows.append(tuple(row))
        object.__setattr__(self, "rows", tuple(rows))


@dataclass(frozen=True)
class IsolatedInventorySnapshot:
    units: tuple

    def __post_init__(self):
        from services.inventory_repository import InventoryUnit

        if not isinstance(self.units, (list, tuple)) or len(self.units) > MAX_ROWS:
            raise ValueError("Supply a bounded isolated inventory snapshot.")
        units = tuple(self.units)
        if any(not isinstance(unit, InventoryUnit) or not _valid_id(unit.inventory_id) for unit in units):
            raise ValueError("Inventory snapshot needs valid permanent inventory IDs.")
        if len({unit.inventory_id for unit in units}) != len(units):
            raise ValueError("Inventory snapshot contains duplicate IDs.")
        object.__setattr__(self, "units", units)


def _value(field, value):
    """Allow bounded inventory fields; hold reasons and unrelated data stay private."""
    if value is None:
        return None
    if field in {"identity_hold", "repricer_block_reason"}:
        return "Present" if value else None
    if field == "repricer_blocked":
        return value if type(value) is bool else "Unavailable"
    if field in {"price_paid", "total_cost", "payout", "floor_override"}:
        try:
            amount = Decimal(str(value))
            if not amount.is_finite() or abs(amount) > Decimal("999999999999.99"):
                return "Unavailable"
            return format(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), ".2f")
        except (InvalidOperation, ValueError):
            return "Unavailable"
    if field in {"purchase_date", "sale_date"} and isinstance(value, str):
        try:
            return datetime.strptime(value, "%m/%d/%Y").date().isoformat()
        except ValueError:
            return "Unavailable"
    if field in {"status", "style_code", "product_name", "size", "location", "item_type", "platform"}:
        if (isinstance(value, str) and len(value) <= 200
                and not any(ord(character) < 32 or ord(character) == 127 for character in value)):
            return value
    return "Unavailable"


class ReconcilePreview:
    def __init__(self, *, scope, sheet, inventory):
        if scope != "isolated_test":
            raise ValueError("Reconcile preview requires isolated_test scope.")
        if type(sheet) is not CopiedSheetSnapshot or type(inventory) is not IsolatedInventorySnapshot:
            raise ValueError("Supply materialized fake/copied Sheet and isolated inventory snapshots.")
        self.sheet, self.inventory = sheet, inventory

    def snapshot(self):
        # Import only when this explicitly configured preview is requested.
        # The pure computation cannot select default Sheet/database adapters.
        from services.inventory_reconcile import compute_reconcile

        result, by_id = compute_reconcile(
            [list(row) for row in self.sheet.rows],
            {unit.inventory_id: unit for unit in self.inventory.units},
        )
        counts = {name: len(getattr(result, name)) for name in ISSUES}
        counts["floor_override_column_missing"] = int(result.floor_override_column_missing)
        # by_id also includes proposed repricer block changes omitted from the
        # domain's printable RowChange list. They must not disappear in the app.
        changes = [
            {"inventory_id": inventory_id, "field": change.field,
             "old_value": _value(change.field, change.old_value),
             "new_value": _value(change.field, change.new_value)}
            for inventory_id in sorted(by_id)
            for change in by_id[inventory_id]
            if _valid_id(inventory_id) and change.field in FIELDS
        ]
        return {
            "read_only": True, "scope": "isolated_test", "source": "copied_snapshots",
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "needs_review": bool(by_id) or any(counts.values()), "issue_counts": counts,
            "changed_units": len(by_id), "change_count": len(changes),
            "changes": changes[:MAX_DIFF], "truncated": len(changes) > MAX_DIFF,
            "holds_cleared": len(result.holds_cleared), "unblocked_units": len(result.unblocked),
        }


def register_reconcile_preview(app, *, preview=None, inventory_mode="local_test"):
    from flask import jsonify, request, render_template, session

    if preview is not None and (inventory_mode != "local_test" or type(preview) is not ReconcilePreview):
        raise ValueError("Reconcile preview is restricted to explicit isolated test snapshots.")

    @app.get("/reconcile")
    def reconcile_page():
        return render_template("reconcile.html", current_section="operations")

    @app.get("/api/operations/reconcile-preview")
    def reconcile_snapshot():
        authenticated_at = session.get("authenticated_at")
        if (type(authenticated_at) not in {int, float}
                or not 0 <= time.time() - authenticated_at < 12 * 60 * 60):
            return jsonify(error="Sign in to the isolated test preview."), 401
        if request.args:
            return jsonify(error="Reconcile preview takes no parameters."), 400
        if (not request.is_secure or request.headers.get("Sec-Fetch-Site") == "cross-site"
                or request.headers.get("X-Scan-Request") != "1"
                or request.headers.get("Origin") not in {None, request.host_url.rstrip("/")}):
            return jsonify(error="Open the reconcile preview in InventoryIQ."), 403
        if preview is None or inventory_mode != "local_test":
            return jsonify(error="Isolated reconcile snapshots are not configured."), 503
        try:
            return jsonify(**preview.snapshot())
        except Exception:
            # Headers, malformed cells and provider errors may contain secrets.
            return jsonify(error="The copied snapshots could not be reconciled. Review their schema and data."), 503
