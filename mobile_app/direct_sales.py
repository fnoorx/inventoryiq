"""Isolated, reviewed one-unit direct sales with the Sheet Sheet mirror.

This controller accepts only a separate SQLite file, an in-memory copied
Sheet and a fake listing GET reader. It cannot call StockX, Google Sheets or
the production database. Sale/unit/undo/Activity rows commit before any Sheet
attempt; a lost reply can be recovered by the saved request UUID.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import threading
from uuid import UUID, uuid4

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import select, update

from mobile_app.direct_sale_preview import (
    CartonClaim, DirectSaleRequest, InactiveListingVerification,
    ListingSnapshot, SaleClaim, UnitSnapshot, preview_direct_sale,
)
from mobile_app.direct_sale_sheet import TORONTO, direct_sale_sheet_fields
from mobile_app.workflow_storage import (SHARED_SCOPES, begin_workflow_write, validate_workflow_storage,
                                         validate_copied_workflow_sheet)
from services.activity_events import record_activity
from services.database_tables import (
    activity_events, app_sale_items, app_sales, inventory_audit,
    inventory_units, packing_cartons, packing_items,
)
from services.inventory_repository import (
    audit_text, join_fields, split_fields, to_money,
)
from services.inventory_service import parse_sheet_money, sheet_value
from services.sheet_unit_writer import shows_value, write_unit_fields
from services.sheets import resolve_sheet_columns


REVIEW_SECONDS = 600
SALE_FIELDS = ("status", "sale_date", "platform", "payout")
IDENTITY_FIELDS = ("inventory_id", "product_name", "style_code", "size",
                   "identity_hold", "stockx_listing_id", "order_number")
REQUEST_ID = re.compile(r"[0-9a-f]{32}\Z")
A1_CELL = re.compile(r"([A-Z]+)([1-9][0-9]*)\Z")


def _owner(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 128
            or not all(char.isascii() and (char.isalnum() or char in "_-") for char in value)):
        raise ValueError("Use a signed-in owner.")
    return value


def _uuid4(value):
    try:
        parsed = UUID(value)
    except (AttributeError, TypeError, ValueError):
        raise ValueError("Use a new app request UUID.") from None
    if not isinstance(value, str) or not REQUEST_ID.fullmatch(value) or parsed.version != 4:
        raise ValueError("Use a new app request UUID.")
    return value


def _hash(value):
    encoded = json.dumps(value, sort_keys=True, default=str, separators=(",", ":"))
    return sha256(encoded.encode("utf-8")).hexdigest()


def _now(clock):
    value = clock()
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("The clock must provide an aware time.")
    return value


def _stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds")


class CopiedSalesSheet:
    """In-memory copy with the three methods used by the existing ID writer."""

    def __init__(self, rows, *, persistence_path=None):
        if (not isinstance(rows, list) or not rows or any(
                not isinstance(row, list) or any(not isinstance(cell, str) for cell in row)
                for row in rows)):
            raise ValueError("Supply the Sheet as text rows.")
        self._lock = threading.RLock()
        self._path = Path(persistence_path).resolve() if persistence_path is not None else None
        if self._path is not None and self._path.exists():
            rows = json.loads(self._path.read_text(encoding="utf-8"))
        if self._path is not None:
            self._validate(rows)
        self._rows = [row[:] for row in rows]
        if self._path is not None and not self._path.exists():
            self._save(self._rows)

    @staticmethod
    def _validate(rows):
        from services.inventory_repository import is_valid_inventory_id
        if (not isinstance(rows, list) or not rows or any(
                not isinstance(row, list) or any(not isinstance(cell, str) for cell in row)
                for row in rows)):
            raise ValueError("Supply the Sheet as text rows.")
        columns = resolve_sheet_columns(rows[0], required=("inventory_id",))
        index = columns["inventory_id"] - 1
        ids = [row[index].strip().upper() for row in rows[1:] if len(row) > index and row[index].strip()]
        if any(not is_valid_inventory_id(inventory_id) for inventory_id in ids):
            raise ValueError("Sheet contains an invalid Inventory ID.")
        if len(ids) != len(set(ids)):
            raise ValueError("Sheet contains duplicate Inventory IDs.")

    def _save(self, rows):
        if self._path is None:
            return
        self._validate(rows)
        if not self._path.parent.is_dir():
            raise ValueError("Sheet directory does not exist.")
        temporary = self._path.with_name(f".{self._path.name}.{uuid4().hex}.tmp")
        with temporary.open("x", encoding="utf-8", newline="\n") as output:
            json.dump(rows, output, ensure_ascii=False, separators=(",", ":"))
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, self._path)

    def append_copied_row(self, row):
        with self._lock:
            candidate = [existing[:] for existing in self._rows] + [row[:]]
            self._save(candidate)
            self._rows = candidate

    def get_all_values(self):
        with self._lock:
            return [row[:] for row in self._rows]

    def replace_reviewed(self, before, after):
        """Replace only an exact reviewed tab, or recognize its saved result."""
        with self._lock:
            self._validate(before)
            self._validate(after)
            if self._rows == after:
                return
            if self._rows != before:
                raise ValueError("Sheet changed. Review again.")
            candidate = [row[:] for row in after]
            try:
                self._save(candidate)
            except Exception:
                # A replaced file can be durable even when its reply is lost.
                # Retain that complete result in memory, but still require the
                # caller to review the uncertain operation before DB recovery.
                if self._path is not None and self._path.is_file():
                    try:
                        saved = json.loads(self._path.read_text(encoding="utf-8"))
                        self._validate(saved)
                        if saved == candidate:
                            self._rows = [row[:] for row in saved]
                    except (OSError, ValueError, TypeError):
                        pass
                raise
            self._rows = candidate
            if self.get_all_values() != after:
                raise ValueError("Unexpected Sheet changes. Review before retrying.")

    def col_values(self, one_based_column):
        with self._lock:
            return [row[one_based_column - 1] if len(row) >= one_based_column else ""
                    for row in self._rows]

    def batch_update(self, updates, value_input_option):
        if value_input_option != "USER_ENTERED":
            raise ValueError("Only copied user-entered cells are supported.")
        with self._lock:
            candidate = [row[:] for row in self._rows]
            for update in updates:
                match = A1_CELL.fullmatch(update.get("range", ""))
                values = update.get("values")
                if not match or not isinstance(values, list) or len(values) != 1 or len(values[0]) != 1:
                    raise ValueError("Sheet update must target one cell.")
                column = 0
                for letter in match.group(1):
                    column = column * 26 + ord(letter) - ord("A") + 1
                row_index = int(match.group(2)) - 1
                if row_index <= 0 or row_index >= len(candidate):
                    raise ValueError("Sheet update moved outside existing unit rows.")
                row = candidate[row_index]
                while len(row) < column:
                    row.append("")
                row[column - 1] = str(values[0][0])
            self._save(candidate)
            self._rows = candidate


class FakeListingReader:
    """Mutable copied statuses; each read simulates a fresh authenticated GET."""

    def __init__(self, statuses=None):
        if statuses is not None and not isinstance(statuses, dict):
            raise ValueError("Use copied listing statuses for the fake reader.")
        self.statuses = dict(statuses or {})
        self.calls = []

    def read_get(self, inventory_id, listing_id, now):
        self.calls.append((inventory_id, listing_id))
        state = self.statuses.get(listing_id, "unknown")
        if state not in {"active", "inactive", "unknown"}:
            state = "unknown"
        proof = (InactiveListingVerification(
            inventory_id=inventory_id, listing_id=listing_id,
            observed_status="INACTIVE", observed_at=_stamp(now),
            source="stockx_authenticated_get", read_id=uuid4().hex,
        ) if state == "inactive" else None)
        return ListingSnapshot(inventory_id, listing_id, state, proof)


class IsolatedDirectSales:
    """One physical unit per sale; no factory constructs this by default."""

    def __init__(self, *, engine, scope, test_database_path, sheet, listing_reader, now=None):
        path = validate_workflow_storage(engine, scope, test_database_path)
        if scope == 'business':
            # Production: the guarded live Sheet and real read-only listing GETs.
            from mobile_app.listing_evidence import StockxListingEvidence
            validate_copied_workflow_sheet(sheet, scope)
            if type(listing_reader) is not StockxListingEvidence:
                raise ValueError('Business sales require verified StockX listing reads.')
        elif not isinstance(sheet, CopiedSalesSheet) or not isinstance(listing_reader, FakeListingReader):
            raise ValueError("Supply only Sheet and fake listing readers.")
        if scope == 'business_rehearsal':
            validate_copied_workflow_sheet(sheet, scope)
            if type(listing_reader) is not FakeListingReader:
                raise ValueError('Rehearsal requires the fake listing adapter.')
        self.engine, self.path = engine, path
        self.scope = scope
        self.sheet, self.listing_reader = sheet, listing_reader
        self.clock = now or (lambda: datetime.now(timezone.utc))
        self._signer = URLSafeTimedSerializer(secrets.token_bytes(32), salt="isolated-direct-sale")
        self._lock = threading.RLock()

    @staticmethod
    def _unit(connection, inventory_id):
        return connection.execute(select(inventory_units).where(
            inventory_units.c.inventory_id == inventory_id)).mappings().one_or_none()

    @staticmethod
    def _claims(connection, inventory_id, owner):
        packed = connection.execute(select(packing_items).where(
            packing_items.c.inventory_id == inventory_id)).mappings().all()
        sold = connection.execute(select(app_sale_items.c.inventory_id,
            app_sales.c.sale_id, app_sales.c.state).join(
            app_sales, app_sale_items.c.sale_id == app_sales.c.sale_id).where(
            app_sale_items.c.inventory_id == inventory_id)).mappings().all()
        active = [row for row in packed if row["state"] == "packed"]
        shipment_carton, contents = None, []
        if len(active) == 1 and active[0]["owner"] == owner:
            carton_id = active[0]["carton_id"]
            shipment_carton = connection.execute(select(packing_cartons).where(
                packing_cartons.c.carton_id == carton_id,
                packing_cartons.c.owner == owner,
                packing_cartons.c.state == "sealed")).mappings().one_or_none()
            if shipment_carton is not None:
                contents = connection.execute(select(packing_items).where(
                    packing_items.c.carton_id == carton_id,
                    packing_items.c.state == "packed").order_by(packing_items.c.assignment_id)).mappings().all()
        cartons = [CartonClaim(inventory_id, row["carton_id"], row["state"],
                              len(contents) == 1 and contents[0]["assignment_id"] == row["assignment_id"])
                   for row in packed]
        sales = [SaleClaim(inventory_id, row["sale_id"], row["state"]) for row in sold]
        carton_evidence = {"assignments": [dict(row) for row in packed],
                           "sealed_carton": dict(shipment_carton) if shipment_carton is not None else None,
                           "sealed_contents": [dict(row) for row in contents]}
        return cartons, sales, _hash(carton_evidence), _hash([dict(row) for row in sold])

    def _preview(self, connection, sale, now, owner):
        unit = self._unit(connection, sale.inventory_id)
        cartons, sales, carton_hash, sale_hash = self._claims(connection, sale.inventory_id, owner)
        if unit is None:
            units = {}
            listings = {sale.inventory_id: []}
        else:
            try:
                cost = str(to_money(unit["total_cost"])) if unit["total_cost"] is not None else None
            except (ValueError, TypeError):
                cost = None
            units = {sale.inventory_id: [UnitSnapshot(
                unit["inventory_id"], unit["status"], cost,
                unit["identity_hold"], unit["stockx_listing_id"])]}
            listing_id = unit["stockx_listing_id"]
            listings = {sale.inventory_id: [self.listing_reader.read_get(
                sale.inventory_id, listing_id, now)] if listing_id else []}
        preview = preview_direct_sale(sale, units_by_id=units,
            cartons_by_id={sale.inventory_id: cartons},
            sales_by_id={sale.inventory_id: sales}, listings_by_id=listings,
            now=now)
        extra = []
        if unit is not None:
            if unit["order_number"]:
                extra.append("existing_order_number")
            if unit["sale_date"] or unit["platform"] or unit["payout"] is not None:
                extra.append("existing_sale_fields")
            if unit["sheet_sync_status"] != "synced" or unit["sheet_pending_fields"]:
                extra.append("prior_sheet_sync_pending")
        if extra:
            from dataclasses import replace
            preview = replace(preview, holds=tuple(dict.fromkeys((*preview.holds, *extra))),
                              ready_for_confirmation=False)
        return preview, unit, carton_hash, sale_hash

    def review(self, *, owner, sale: DirectSaleRequest):
        owner = _owner(owner)
        if not isinstance(sale, DirectSaleRequest):
            raise ValueError("Supply one direct-sale request without buyer details.")
        now = _now(self.clock)
        with self.engine.connect() as connection:
            preview, unit, carton_hash, sale_hash = self._preview(connection, sale, now, owner)
        token = None
        if preview.ready_for_confirmation:
            token = self._signer.dumps({"owner": owner, "inventory_id": sale.inventory_id,
                "request": _hash(asdict(sale)), "unit": _hash(dict(unit)),
                "cartons": carton_hash, "sales": sale_hash})
        return {"scope": self.scope, "preview": asdict(preview),
                "product": ({key: unit[key] for key in ("product_name", "style_code", "size")} if unit else None),
                "review_token": token, "expires_in_seconds": REVIEW_SECONDS}

    def _result(self, row, inventory_id):
        return {"scope": self.scope, "sale_id": row["sale_id"], "inventory_id": inventory_id,
                "state": row["state"], "mirror_state": row["mirror_state"]}

    def get_by_request_id(self, *, owner, request_id):
        owner, request_id = _owner(owner), _uuid4(request_id)
        with self.engine.connect() as connection:
            row = connection.execute(select(app_sales, app_sale_items.c.inventory_id).join(
                app_sale_items, app_sales.c.sale_id == app_sale_items.c.sale_id).where(
                app_sales.c.request_id == request_id,
                app_sales.c.owner == owner)).mappings().one_or_none()
        return self._result(row, row["inventory_id"]) if row is not None else None

    def get(self, *, owner, sale_id):
        owner, sale_id = _owner(owner), _uuid4(sale_id)
        with self.engine.connect() as connection:
            row = connection.execute(select(app_sales, app_sale_items.c.inventory_id).join(
                app_sale_items, app_sales.c.sale_id == app_sale_items.c.sale_id).where(
                app_sales.c.sale_id == sale_id,
                app_sales.c.owner == owner)).mappings().one_or_none()
        return self._result(row, row["inventory_id"]) if row is not None else None

    def _sale_contexts(self, owner):
        return select(app_sales.c.sale_id, app_sales.c.state, app_sales.c.mirror_state,
                      app_sales.c.sold_at, app_sales.c.item_price, app_sales.c.net_received,
                      app_sales.c.profit, inventory_units.c.inventory_id,
                      inventory_units.c.product_name, inventory_units.c.style_code,
                      inventory_units.c.size).select_from(app_sales.join(
                          app_sale_items, app_sales.c.sale_id == app_sale_items.c.sale_id).join(
                              inventory_units, app_sale_items.c.inventory_id == inventory_units.c.inventory_id)
                      ).where(app_sales.c.owner == _owner(owner), app_sales.c.channel == "direct")

    def sale_context(self, *, owner, sale_id=None, inventory_id=None):
        from mobile_app.direct_sale_preview import _inventory_id
        query = self._sale_contexts(owner)
        if sale_id is not None:
            query = query.where(app_sales.c.sale_id == _uuid4(sale_id))
        else:
            query = query.where(app_sale_items.c.inventory_id == _inventory_id(inventory_id),
                                app_sale_items.c.released_at.is_(None))
        with self.engine.connect() as connection:
            row = connection.execute(query).mappings().one_or_none()
        return dict(row) if row is not None else None

    def awaiting_payouts(self, *, owner):
        query = self._sale_contexts(owner).where(
            app_sales.c.state == "sold", app_sales.c.mirror_state == "awaiting_net",
            app_sales.c.net_received.is_(None), app_sale_items.c.released_at.is_(None),
        ).order_by(app_sales.c.sold_at.desc(), app_sales.c.sale_id.desc()).limit(20)
        with self.engine.connect() as connection:
            return [dict(row) for row in connection.execute(query).mappings()]

    def confirm(self, *, owner, sale: DirectSaleRequest, request_id, review_token):
        owner, request_id = _owner(owner), _uuid4(request_id)
        if not isinstance(sale, DirectSaleRequest):
            raise ValueError("Supply one reviewed direct sale.")
        with self._lock:
            with self.engine.connect() as connection:
                request_owner = connection.execute(select(app_sales.c.owner).where(
                    app_sales.c.request_id == request_id)).scalar_one_or_none()
            if request_owner is not None and request_owner != owner:
                raise ValueError("This request ID belongs to another sale.")
            prior = self.get_by_request_id(owner=owner, request_id=request_id)
            if prior is not None:
                with self.engine.connect() as connection:
                    saved = connection.execute(select(app_sales.c.review_fingerprint).where(
                        app_sales.c.request_id == request_id)).scalar_one()
                if saved != _hash(asdict(sale)):
                    raise ValueError("This request ID belongs to another sale.")
                return prior
            try:
                if not isinstance(review_token, str) or len(review_token) > 1600:
                    raise BadSignature("invalid")
                reviewed = self._signer.loads(review_token, max_age=REVIEW_SECONDS)
            except (BadSignature, SignatureExpired):
                raise ValueError("Review this sale again before confirming.") from None
            if (not isinstance(reviewed, dict) or reviewed.get("owner") != owner
                    or reviewed.get("inventory_id") != sale.inventory_id
                    or reviewed.get("request") != _hash(asdict(sale))):
                raise ValueError("Review this sale again before confirming.")
            now = _now(self.clock)
            with self.engine.connect() as connection:
                begin_workflow_write(connection)
                try:
                    # A second fake GET is required at confirmation. The
                    # trusted production reader and final-write recheck do
                    # not exist in this isolated controller.
                    preview, unit, carton_hash, sale_hash = self._preview(connection, sale, now, owner)
                    if (not preview.ready_for_confirmation or unit is None
                            or reviewed.get("unit") != _hash(dict(unit))
                            or reviewed.get("cartons") != carton_hash
                            or reviewed.get("sales") != sale_hash):
                        raise ValueError("The unit, listing or sale claims changed. Review again.")
                    projected = (direct_sale_sheet_fields(preview)
                                 if preview.net_received is not None else None)
                    sale_date = (projected["sale_date"] if projected else
                        datetime.fromisoformat(preview.sold_at).astimezone(TORONTO).strftime("%m/%d/%Y"))
                    old_values = {key: unit[key] for key in
                                  (*SALE_FIELDS, "sheet_pending_fields", "updated_at", *IDENTITY_FIELDS)}
                    old_values["total_cost"] = str(to_money(unit["total_cost"]))
                    current_pending = unit["sheet_pending_fields"]
                    if current_pending:
                        raise ValueError("The unit has an earlier Sheet update pending.")
                    new_values = {"status": "Sold", "sale_date": sale_date,
                                  "platform": "Direct", "payout": projected["payout"] if projected else None,
                                  "sheet_pending_fields": ",".join(sorted(SALE_FIELDS)) if projected else None,
                                  "updated_at": _stamp(now)}
                    sale_id = uuid4().hex
                    sale_row = {"sale_id": sale_id, "request_id": request_id,
                        "owner": owner, "channel": "direct", "state": "sold",
                        "sold_at": preview.sold_at, "item_price": preview.item_price,
                        "net_received": preview.net_received,
                        "platform_fee": preview.platform_fee,
                        "processing_fee": preview.processing_fee,
                        "shipping_charged": preview.shipping_charged,
                        "postage_paid": preview.postage_paid, "sales_tax": preview.sales_tax,
                        "profit": preview.profit,
                        "mirror_state": "pending" if projected else "awaiting_net",
                        "review_fingerprint": _hash(asdict(sale)),
                        "old_values_json": json.dumps(old_values, default=str, sort_keys=True),
                        "created_at": _stamp(now)}
                    connection.execute(app_sales.insert().values(**sale_row))
                    connection.execute(app_sale_items.insert().values(
                        sale_id=sale_id, inventory_id=sale.inventory_id))
                    changed = connection.execute(update(inventory_units).where(
                        inventory_units.c.inventory_id == sale.inventory_id,
                        inventory_units.c.status == unit["status"],
                        inventory_units.c.updated_at == unit["updated_at"],
                    ).values(**new_values))
                    if changed.rowcount != 1:
                        raise ValueError("The unit changed. Review again.")
                    for field in (*SALE_FIELDS, "sheet_pending_fields"):
                        if old_values[field] == new_values[field]:
                            continue
                        connection.execute(inventory_audit.insert().values(
                            audit_id=uuid4().hex, inventory_id=sale.inventory_id,
                            field=field, old_value=audit_text(old_values[field]),
                            new_value=audit_text(new_values[field]),
                            source="app_direct_sale", changed_at=_stamp(now)))
                    record_activity(connection, event_key=f"direct-sale:{request_id}:saved",
                        kind="sale.direct", status="completed", severity="info",
                        title="Direct sale saved",
                        summary=f"Direct sale saved for {sale.inventory_id}.",
                        action_url=f"/direct-sales?sale={sale_id}")
                    connection.commit()
                except Exception:
                    connection.rollback()
                    raise
            if projected is not None:
                try:
                    self._attempt_mirror(sale_id=sale_id, inventory_id=sale.inventory_id)
                except Exception:
                    # The DB sale is already committed. Preserve its pending
                    # fields and require review rather than claiming success.
                    self._set_mirror_state(sale_id, "needs_review", sale.inventory_id)
            return self.get_by_request_id(owner=owner, request_id=request_id)

    def _set_mirror_state(self, sale_id, state, inventory_id=None):
        with self.engine.begin() as connection:
            if self.scope in SHARED_SCOPES:
                begin_workflow_write(connection)
            connection.execute(update(app_sales).where(app_sales.c.sale_id == sale_id).values(mirror_state=state))
            if state in ("needs_review", "reconciliation_required") and inventory_id is not None:
                # flush_pending can clear this flag before the whole-tab diff.
                # Keep the exact unit queued when that final check fails.
                connection.execute(update(inventory_units).where(
                    inventory_units.c.inventory_id == inventory_id,
                    inventory_units.c.sheet_pending_fields.is_(None),
                ).values(sheet_pending_fields=",".join(sorted(SALE_FIELDS))))

    @staticmethod
    def _unit_matches_saved_sale(unit, old, approved, inventory_id):
        if unit is None or unit["inventory_id"] != inventory_id:
            return False
        if any(field not in old or unit[field] != old[field] for field in IDENTITY_FIELDS):
            return False
        try:
            cost = str(to_money(unit["total_cost"]))
        except (TypeError, ValueError):
            return False
        return (old.get("total_cost") == cost
                and all(unit[field] == approved[field] for field in SALE_FIELDS))

    def _attempt_mirror(self, *, sale_id, inventory_id):
        """Compare copied tab by ID before any write, then diff its whole state."""
        # A purchase or another phone request may append to the same copied
        # tab. Hold its shared lock from snapshot through the full-tab diff.
        with self.sheet._lock:
            return self._attempt_mirror_locked(sale_id=sale_id, inventory_id=inventory_id)

    def _attempt_mirror_locked(self, *, sale_id, inventory_id):
        with self.engine.connect() as connection:
            sale = connection.execute(select(app_sales).where(
                app_sales.c.sale_id == sale_id)).mappings().one()
            unit = self._unit(connection, inventory_id)
            claimed_id = connection.execute(select(app_sale_items.c.inventory_id).where(
                app_sale_items.c.sale_id == sale_id)).scalar_one_or_none()
        if sale["mirror_state"] == "reconciliation_required":
            return "reconciliation_required"
        if sale["mirror_state"] == "awaiting_net" or sale["net_received"] is None:
            return "awaiting_net"
        old = json.loads(sale["old_values_json"])
        approved = {"status": "Sold", "sale_date": datetime.fromisoformat(
            sale["sold_at"]).astimezone(TORONTO).strftime("%m/%d/%Y"),
            "platform": "Direct", "payout": Decimal(sale["net_received"])}
        if (claimed_id != inventory_id or not self._unit_matches_saved_sale(
                unit, old, approved, inventory_id)):
            self._set_mirror_state(sale_id, "needs_review", inventory_id)
            return "needs_review"
        expected = approved
        before = self.sheet.get_all_values()
        try:
            columns = resolve_sheet_columns(before[0], required=(
                "inventory_id", *SALE_FIELDS, "order_number", "total_cost"))
        except Exception:
            self._set_mirror_state(sale_id, "needs_review", inventory_id)
            return "needs_review"
        rows = [index for index, row in enumerate(before[1:], start=1)
                if sheet_value(row, columns["inventory_id"]).strip().upper() == inventory_id]
        if len(rows) != 1:
            self._set_mirror_state(sale_id, "needs_review", inventory_id)
            return "needs_review"
        row_index = rows[0]
        shown = before[row_index]
        try:
            shown_cost = parse_sheet_money(sheet_value(shown, columns["total_cost"]))
        except ValueError:
            shown_cost = None
        if (sheet_value(shown, columns["order_number"]).strip()
                or shown_cost != Decimal(old["total_cost"])):
            self._set_mirror_state(sale_id, "needs_review", inventory_id)
            return "needs_review"
        all_old = all(shows_value(field, sheet_value(shown, columns[field]), old[field])
                      for field in SALE_FIELDS)
        all_new = all(shows_value(field, sheet_value(shown, columns[field]), expected[field])
                      for field in SALE_FIELDS)
        if not all_old and not all_new:
            self._set_mirror_state(sale_id, "needs_review", inventory_id)
            return "needs_review"
        write_uncertain = False
        if not all_new:
            if set(split_fields(unit["sheet_pending_fields"])) - set(SALE_FIELDS):
                # The generic flush writes every pending field. This mirror
                # is approved to write the four sale fields only.
                self._set_mirror_state(sale_id, "needs_review", inventory_id)
                return "needs_review"
            try:
                result = write_unit_fields(self.sheet, {inventory_id: approved})
                write_uncertain = bool(result.error or result.not_in_sheet
                    or result.duplicate_rows or result.moved or result.overwritten
                    or result.missing_columns)
                if result.overwritten:
                    from services.phone_inventory import PhoneInventoryRepository
                    repository = PhoneInventoryRepository.for_engine(self.engine)
                    for holder, fields in result.overwritten.items():
                        repository.add_sheet_pending(holder, fields)
            except Exception:
                write_uncertain = True
        try:
            after = self.sheet.get_all_values()
        except Exception:
            self._set_mirror_state(sale_id, "reconciliation_required", inventory_id)
            return "reconciliation_required"
        allowed = {(row_index, columns[field] - 1) for field in SALE_FIELDS}
        row_count = max(len(before), len(after))
        unexpected = False
        for index in range(row_count):
            prior = before[index] if index < len(before) else []
            current = after[index] if index < len(after) else []
            for column in range(max(len(prior), len(current))):
                left = prior[column] if column < len(prior) else ""
                right = current[column] if column < len(current) else ""
                if left != right and (index, column) not in allowed:
                    unexpected = True
        shown_after = after[row_index] if row_index < len(after) else []
        if unexpected:
            # The next retry cannot use the already-mutated tab as its new
            # baseline. Reconciliation must be an explicit separate action.
            self._set_mirror_state(sale_id, "reconciliation_required", inventory_id)
            return "reconciliation_required"
        if any(not shows_value(field,
                sheet_value(shown_after, columns[field]), expected[field]) for field in SALE_FIELDS):
            self._set_mirror_state(sale_id, "needs_review", inventory_id)
            return "needs_review"
        if write_uncertain:
            self._set_mirror_state(sale_id, "needs_review", inventory_id)
            return "needs_review"
        with self.engine.begin() as connection:
            if self.scope in SHARED_SCOPES:
                begin_workflow_write(connection)
            latest_sale_state = connection.execute(select(app_sales.c.mirror_state).where(
                app_sales.c.sale_id == sale_id)).scalar_one()
            latest_unit = self._unit(connection, inventory_id)
            if latest_sale_state == "reconciliation_required":
                return "reconciliation_required"
            if not self._unit_matches_saved_sale(
                    latest_unit, old, approved, inventory_id):
                connection.execute(update(app_sales).where(
                    app_sales.c.sale_id == sale_id).values(mirror_state="needs_review"))
                connection.execute(update(inventory_units).where(
                    inventory_units.c.inventory_id == inventory_id,
                    inventory_units.c.sheet_pending_fields.is_(None),
                ).values(sheet_pending_fields=",".join(sorted(SALE_FIELDS))))
                return "needs_review"
            pending = latest_unit["sheet_pending_fields"]
            remaining = join_fields(set(split_fields(pending)) - set(SALE_FIELDS))
            if pending != remaining:
                # A concurrent unrelated pending field remains queued.
                connection.execute(update(inventory_units).where(
                    inventory_units.c.inventory_id == inventory_id).values(sheet_pending_fields=remaining))
            connection.execute(update(app_sales).where(app_sales.c.sale_id == sale_id).values(
                mirror_state="synced"))
            record_activity(connection, event_key=f"direct-sale:{sale_id}:mirror",
                kind="sale.sheet_mirror", status="completed", severity="info",
                title="Direct sale mirrored",
                summary=f"Sheet row for {inventory_id} matches the saved sale.",
                action_url=f"/stock/{inventory_id}")
        return "synced"

    def review_sheet_retry(self, *, owner, inventory_id):
        owner = _owner(owner)
        with self.engine.connect() as connection:
            row = connection.execute(select(app_sales, app_sale_items.c.inventory_id).join(
                app_sale_items, app_sales.c.sale_id == app_sale_items.c.sale_id).where(
                app_sale_items.c.inventory_id == inventory_id,
                app_sale_items.c.released_at.is_(None),
                app_sales.c.owner == owner)).mappings().one_or_none()
        if row is None:
            raise ValueError("Sale was not found by inventory ID.")
        if row["net_received"] is None:
            raise ValueError("Review net received before mirroring this sale.")
        if row["mirror_state"] == "synced":
            raise ValueError("This Sheet sale is already synced.")
        if row["mirror_state"] == "reconciliation_required":
            raise ValueError("Reconcile the unexpected Sheet change before retrying.")
        token = self._signer.dumps({"owner": owner, "inventory_id": inventory_id,
            "sale_id": row["sale_id"],
            "sale": _hash({name: row[name] for name in app_sales.c.keys()}),
            "sheet": _hash(self.sheet.get_all_values())})
        return {"scope": self.scope, "inventory_id": inventory_id,
                "sale_id": row["sale_id"], "mirror_state": row["mirror_state"],
                "review_token": token, "expires_in_seconds": REVIEW_SECONDS}

    def confirm_sheet_retry(self, *, owner, inventory_id, request_id, review_token):
        owner, request_id = _owner(owner), _uuid4(request_id)
        with self._lock:
            with self.engine.connect() as connection:
                prior = connection.execute(select(activity_events.c.detail).where(
                    activity_events.c.event_key == f"direct-sale:retry:{request_id}:started")).scalar_one_or_none()
            if prior is not None:
                existing = self.get_sheet_retry_by_request_id(owner=owner, request_id=request_id)
                if existing is None or existing["inventory_id"] != inventory_id:
                    raise ValueError("This request ID belongs to another Sheet retry.")
                return existing
            try:
                if not isinstance(review_token, str) or len(review_token) > 1600:
                    raise BadSignature("invalid")
                reviewed = self._signer.loads(review_token, max_age=REVIEW_SECONDS)
            except (BadSignature, SignatureExpired):
                raise ValueError("Review the Sheet retry again.") from None
            if (not isinstance(reviewed, dict) or reviewed.get("owner") != owner
                    or reviewed.get("inventory_id") != inventory_id
                    or reviewed.get("sheet") != _hash(self.sheet.get_all_values())):
                raise ValueError("Sheet or sale changed. Review again.")
            with self.engine.connect() as connection:
                sale = connection.execute(select(app_sales).where(
                    app_sales.c.sale_id == reviewed.get("sale_id"),
                    app_sales.c.owner == owner)).mappings().one_or_none()
            if (sale is None or sale["net_received"] is None
                    or sale["mirror_state"] in ("synced", "reconciliation_required")
                    or _hash(dict(sale)) != reviewed.get("sale")):
                raise ValueError("Sheet or sale changed. Review again.")
            with self.engine.begin() as connection:
                record_activity(connection, event_key=f"direct-sale:retry:{request_id}:started",
                    kind="sale.sheet_retry", status="started", severity="info",
                    title="Sale Sheet retry started",
                    summary=f"Sheet retry requested for {inventory_id}.",
                    detail=f"Owner: {owner}\nInventory ID: {inventory_id}",
                    action_url=f"/stock/{inventory_id}")
            result = self._attempt_mirror(sale_id=sale["sale_id"], inventory_id=inventory_id)
            with self.engine.begin() as connection:
                record_activity(connection, event_key=f"direct-sale:retry:{request_id}:result",
                    kind="sale.sheet_retry", status="succeeded" if result == "synced" else "needs_review",
                    severity="info" if result == "synced" else "warning",
                    title="Sale Sheet retry result",
                    summary=f"Sheet retry for {inventory_id} {result.replace('_', ' ')}.",
                    detail=json.dumps({"sale_id": sale["sale_id"], "inventory_id": inventory_id}, sort_keys=True),
                    action_url=f"/stock/{inventory_id}")
            return {"scope": self.scope, "request_id": request_id, "inventory_id": inventory_id,
                    "mirror_state": result, "result_saved": True}

    def get_sheet_retry_by_request_id(self, *, owner, request_id):
        owner, request_id = _owner(owner), _uuid4(request_id)
        with self.engine.connect() as connection:
            started = connection.execute(select(activity_events.c.detail).where(
                activity_events.c.event_key == f"direct-sale:retry:{request_id}:started")).scalar_one_or_none()
            result = connection.execute(select(activity_events.c.status).where(
                activity_events.c.event_key == f"direct-sale:retry:{request_id}:result")).scalar_one_or_none()
        prefix = f"Owner: {owner}\nInventory ID: "
        if started is None or not started.startswith(prefix):
            return None
        inventory_id = started[len(prefix):]
        with self.engine.connect() as connection:
            current = connection.execute(select(app_sales.c.mirror_state).join(
                app_sale_items, app_sales.c.sale_id == app_sale_items.c.sale_id).where(
                app_sale_items.c.inventory_id == inventory_id,
                app_sale_items.c.released_at.is_(None),
                app_sales.c.owner == owner)).scalar_one_or_none()
        return {"scope": self.scope, "request_id": request_id, "inventory_id": inventory_id,
                "mirror_state": current if result is not None and current else "needs_review",
                "result_saved": result is not None}


    def _awaiting_net_rows(self, connection, owner, inventory_id):
        sale = connection.execute(select(app_sales, app_sale_items.c.inventory_id).join(
            app_sale_items, app_sales.c.sale_id == app_sale_items.c.sale_id).where(
            app_sale_items.c.inventory_id == inventory_id, app_sale_items.c.released_at.is_(None),
            app_sales.c.owner == owner)).mappings().one_or_none()
        unit = connection.execute(select(inventory_units).where(
            inventory_units.c.inventory_id == inventory_id)).mappings().one_or_none()
        if (sale is None or unit is None or sale["state"] != "sold" or sale["channel"] != "direct"
                or sale["mirror_state"] != "awaiting_net" or sale["net_received"] is not None
                or unit["status"] != "Sold" or unit["platform"] != "Direct"
                or unit["payout"] is not None or unit["sheet_pending_fields"] is not None
                or unit["identity_hold"]):
            raise ValueError("This sale needs reconciliation before net completion.")
        try:
            old_values = json.loads(sale["old_values_json"])
            expected_date = datetime.fromisoformat(sale["sold_at"]).astimezone(TORONTO).strftime("%m/%d/%Y")
            current_cost = str(to_money(unit["total_cost"])) if unit["total_cost"] is not None else None
        except (TypeError, ValueError, KeyError):
            raise ValueError("This sale needs reconciliation before net completion.") from None
        if (not isinstance(old_values, dict) or old_values.get("total_cost") != current_cost
                or unit["sale_date"] != expected_date or unit["order_number"] is not None):
            raise ValueError("This sale needs reconciliation before net completion.")
        return sale, unit

    def review_net(self, *, owner, inventory_id, net_received, sale_id=None):
        from mobile_app.direct_sale_preview import _amount, _inventory_id
        owner, inventory_id = _owner(owner), _inventory_id(inventory_id)
        amount = _amount(net_received, signed=True)
        if amount is None:
            raise ValueError("Enter the exact net received.")
        with self.engine.connect() as connection:
            sale, unit = self._awaiting_net_rows(connection, owner, inventory_id)
            if sale_id is not None and _uuid4(sale_id) != sale["sale_id"]:
                raise ValueError("This pair belongs to a different sale. Open the saved sale again.")
            cost = to_money(unit["total_cost"]) if unit["total_cost"] is not None else None
            profit = format(Decimal(amount) - cost, ".2f") if cost is not None else None
            snapshot = _hash({"sale": dict(sale), "unit": dict(unit)})
        token = self._signer.dumps({"owner": owner, "inventory_id": inventory_id,
                                    "amount": amount, "snapshot": snapshot})
        return {"scope": self.scope, "inventory_id": inventory_id, "sale_id": sale["sale_id"],
                "net_received": amount, "profit": profit, "review_token": token,
                "expires_in_seconds": REVIEW_SECONDS}

    def confirm_net(self, *, owner, inventory_id, net_received, request_id, review_token, sale_id=None):
        from mobile_app.direct_sale_preview import _amount, _inventory_id
        owner, inventory_id, request_id = _owner(owner), _inventory_id(inventory_id), _uuid4(request_id)
        amount = _amount(net_received, signed=True)
        if amount is None:
            raise ValueError("Enter the exact net received.")
        sale_id = _uuid4(sale_id) if sale_id is not None else None
        event_key = f"direct-sale:net:{request_id}"
        with self._lock, self.engine.connect() as connection:
            begin_workflow_write(connection)
            try:
                prior = connection.execute(select(activity_events.c.detail).where(
                    activity_events.c.event_key == event_key)).scalar_one_or_none()
                expected = {"owner": owner, "inventory_id": inventory_id, "amount": amount}
                if prior is not None:
                    data = json.loads(prior)
                    if (any(data.get(k) != v for k, v in expected.items())
                            or (sale_id is not None and data.get("sale_id") != sale_id)):
                        raise ValueError("This request ID belongs to another net completion.")
                    result = data
                else:
                    try:
                        if not isinstance(review_token, str) or len(review_token) > 1600:
                            raise BadSignature("invalid")
                        reviewed = self._signer.loads(review_token, max_age=REVIEW_SECONDS)
                    except (BadSignature, SignatureExpired):
                        raise ValueError("Review the sale net again.") from None
                    sale, unit = self._awaiting_net_rows(connection, owner, inventory_id)
                    if ((sale_id is not None and sale["sale_id"] != sale_id)
                            or not isinstance(reviewed, dict) or any(reviewed.get(k) != v for k, v in expected.items())
                            or reviewed.get("snapshot") != _hash({"sale": dict(sale), "unit": dict(unit)})):
                        raise ValueError("The sale or unit changed. Review again.")
                    cost = to_money(unit["total_cost"]) if unit["total_cost"] is not None else None
                    profit = format(Decimal(amount) - cost, ".2f") if cost is not None else None
                    stamp = _stamp(_now(self.clock))
                    connection.execute(update(app_sales).where(app_sales.c.sale_id == sale["sale_id"]).values(
                        net_received=amount, profit=profit, mirror_state="pending"))
                    connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == inventory_id).values(
                        payout=Decimal(amount), sheet_pending_fields=",".join(sorted(SALE_FIELDS)), updated_at=stamp))
                    for field, old, new in (("payout", None, amount), ("sheet_pending_fields", None, ",".join(sorted(SALE_FIELDS)))):
                        connection.execute(inventory_audit.insert().values(audit_id=uuid4().hex, inventory_id=inventory_id,
                            field=field, old_value=audit_text(old), new_value=audit_text(new),
                            source="app_direct_sale_net", changed_at=stamp))
                    result = {**expected, "sale_id": sale["sale_id"], "profit": profit, "mirror_state": "pending"}
                    record_activity(connection, event_key=event_key, kind="sale.net_complete", status="completed",
                        severity="info", title="Sale net completed",
                        summary=f"Sale net recorded for {inventory_id}; Sheet retry is pending.",
                        detail=json.dumps(result, sort_keys=True), action_url=f"/direct-sales?retry={inventory_id}")
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return {"scope": self.scope, **result}


    def get_net_request(self, *, owner, request_id):
        owner, request_id = _owner(owner), _uuid4(request_id)
        with self.engine.connect() as connection:
            detail = connection.execute(select(activity_events.c.detail).where(
                activity_events.c.event_key == f"direct-sale:net:{request_id}")).scalar_one_or_none()
        if detail is None:
            return None
        result = json.loads(detail)
        return {"scope": self.scope, **result} if result.get("owner") == owner else None
