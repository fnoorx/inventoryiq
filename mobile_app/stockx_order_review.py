"""Owner-reviewed assignment of an exact StockX order to one physical pair."""

from dataclasses import asdict
from datetime import date
import re
import secrets

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import false, select, update

from mobile_app.workflow_storage import begin_workflow_write
from services.activity_events import record_activity
from services.database_tables import app_sale_items, inventory_units, processed_stockx_orders
from services.inventory_jobs import exclusive
from services.inventory_repository import _unit_from_row, is_valid_inventory_id
from services.phone_inventory import PhoneInventoryRepository, fingerprint, snapshot
from services.sheet_unit_writer import flush_pending, shows_value
from services.sheets import resolve_sheet_columns, verify_inventory_mirror, verify_purchase_rows_unchanged
from services.stockx_order_sheet_sync import (
    ACTIVE_PAYOUT_READY_STATUSES, HISTORICAL_COMPLETED_STATUS, SALE_STATUS_PREFERENCE,
    order_payout, order_sale_changes, order_sheet_payload, sheet_style_matches, sizes_match,
)
from services.stockx_selling import FREE_LISTING_STATUSES


ORDER_NUMBER = re.compile(r"[A-Za-z0-9-]{1,40}")
SALE_FIELDS = ("status", "sale_date", "payout", "platform", "order_number")
REVIEW_SECONDS = 600


class StockxOrderReview:
    def __init__(self, engine, services):
        self.engine, self.services = engine, services
        self.repository = PhoneInventoryRepository.for_engine(engine)
        self.signer = URLSafeTimedSerializer(secrets.token_bytes(32), salt="stockx-order-review")

    def _fetch(self, number):
        if not isinstance(number, str) or not ORDER_NUMBER.fullmatch(number):
            raise ValueError("Use one StockX order number.")
        self.services.ensure_valid_token()
        reader = self.services.reader_factory(4)
        order = reader.order(number)
        if order.get("orderNumber") != number or order.get("status") not in (
                *ACTIVE_PAYOUT_READY_STATUSES, HISTORICAL_COMPLETED_STATUS):
            raise ValueError("StockX has not verified this order as ready for payout.")
        payout = order_payout(order)
        payload = order_sheet_payload(order)
        if (order.get("currencyCode") != "CAD" or (order.get("payout") or {}).get("currencyCode", "CAD") != "CAD"
                or payout is None or payout <= 0 or not payload["style_code"] or not payload["size"]):
            raise ValueError("This order needs a verified product, size and CAD payout.")
        date.fromisoformat(payload["sale_date"])
        product, variant = order["product"], order["variant"]
        return reader, order, {"order_number": number, "product_name": payload["product_name"],
            "style_code": payload["style_code"], "size": payload["size"], "platform": payload["platform"],
            "sale_date": payload["sale_date"], "payout": str(payout),
            "product_id": str(product.get("productId") or ""), "variant_id": str(variant.get("variantId") or ""),
            "item_type": str(product.get("productType") or ""), "listing_id": str(order.get("listingId") or "")}

    @staticmethod
    def _eligible(unit, order):
        return (unit is not None and not unit.order_number and not unit.sale_date and not unit.platform
                and unit.payout is None and not unit.identity_hold and not unit.pending_sheet_fields
                and unit.sheet_sync_status == "synced" and unit.total_cost is not None and unit.total_cost > 0
                and unit.status.strip().lower() in SALE_STATUS_PREFERENCE["STANDARD"]
                and sheet_style_matches(unit.style_code, order["style_code"]) and sizes_match(unit.size, order["size"])
                and all(not getattr(unit, f"stockx_{field}") or not order[field]
                        or getattr(unit, f"stockx_{field}") == order[field] for field in ("product_id", "variant_id")))

    def _saved(self, connection, number):
        units = connection.execute(select(inventory_units).where(inventory_units.c.order_number == number).limit(2)).mappings().all()
        if units:
            unit = units[0] if len(units) == 1 else None
            if unit is not None and unit["status"] == "Sold" and (unit["platform"] or "").startswith("StockX"):
                return {"inventory_id": unit["inventory_id"], "sheet_pending": unit["sheet_sync_status"] != "synced"
                        or bool(unit["sheet_pending_fields"])}
            raise ValueError("The order already appears in inventory and needs reconciliation.")
        if connection.scalar(select(processed_stockx_orders.c.order_number).where(processed_stockx_orders.c.order_number == number)):
            raise ValueError("The order is already recorded. Review its saved inventory history.")
        return None

    @staticmethod
    def _pair(unit):
        return {field: getattr(unit, field) for field in (
            "inventory_id", "product_name", "style_code", "size", "location", "purchase_date", "status")}

    @staticmethod
    def _assert_listing_owner(connection, listing_id, inventory_id):
        if listing_id and connection.scalar(select(inventory_units.c.inventory_id).where(
                inventory_units.c.stockx_listing_id == listing_id,
                inventory_units.c.inventory_id != inventory_id).limit(1)):
            raise ValueError("The sold listing is linked to another inventory pair. Review that pair first.")

    def state(self, *, owner, order_number):
        with self.engine.connect() as connection:
            saved = self._saved(connection, order_number)
        if saved:
            return {"saved": saved}
        _, _, order = self._fetch(order_number)
        return {"order": order, "pairs": [self._pair(unit) for unit in self.repository.list_units() if self._eligible(unit, order)]}

    def _plan(self, number, inventory_id):
        if not isinstance(inventory_id, str) or not is_valid_inventory_id(inventory_id):
            raise ValueError("Choose an exact inventory pair.")
        reader, raw, order = self._fetch(number)
        unit = self.repository.get(inventory_id)
        if not self._eligible(unit, order):
            raise ValueError("Choose an unsold, synced pair with this exact style and size.")
        with self.engine.connect() as connection:
            self._assert_listing_owner(connection, order["listing_id"], inventory_id)
        if unit.stockx_listing_id and raw.get("listingId") != unit.stockx_listing_id:
            listing = reader.listing(unit.stockx_listing_id)
            if (listing.get("listingId") != unit.stockx_listing_id or
                    listing.get("status") not in FREE_LISTING_STATUSES):
                raise ValueError("That pair is tied to a different StockX listing.")
        sheet = self.services.sheet_factory()
        rows = sheet.get_all_values()
        order_column = resolve_sheet_columns(rows[0] if rows else [], required=("order_number",))["order_number"] - 1
        if any(len(row) > order_column and str(row[order_column]).strip() == number for row in rows[1:]):
            raise ValueError("This order already appears in the Sheet. Reconcile it before recording a sale.")
        expected = {field: getattr(unit, field) for field in (*SALE_FIELDS, "style_code", "size", "total_cost")}
        position = verify_inventory_mirror(sheet, inventory_id, expected, rows=rows)
        changes = order_sale_changes(unit, order, order_payout(raw))
        digest = fingerprint({"order": order, "listing": raw.get("listingId"), "unit": asdict(unit),
                              "sheet": rows[position - 1]})
        return order, unit, changes, sheet, rows, position, digest

    def review(self, *, owner, order_number, inventory_id):
        with self.engine.connect() as connection:
            saved = self._saved(connection, order_number)
        if saved:
            return {"saved": saved}
        order, unit, _, _, _, _, digest = self._plan(order_number, inventory_id)
        token = self.signer.dumps({"owner": owner, "order": order_number, "pair": inventory_id, "digest": digest})
        return {"order": order, "pair": self._pair(unit), "review_token": token}

    def confirm(self, *, owner, order_number, inventory_id, review_token):
        try:
            token = self.signer.loads(review_token, max_age=REVIEW_SECONDS)
        except (BadSignature, TypeError):
            raise ValueError("Review this order and pair again.") from None
        if (token.get("owner"), token.get("order"), token.get("pair")) != (owner, order_number, inventory_id):
            raise ValueError("Review this order and pair again.")
        with exclusive("StockX order review", wait_seconds=0):
            with self.engine.connect() as connection:
                saved = self._saved(connection, order_number)
            if saved:
                if saved["inventory_id"] != inventory_id:
                    raise ValueError("This order is already linked to another pair.")
                return {"saved": saved}
            order, unit, changes, sheet, before_sheet, position, digest = self._plan(order_number, inventory_id)
            if token.get("digest") != digest:
                raise ValueError("The order, pair or Sheet changed. Review again.")
            with self.engine.begin() as connection:
                if connection.dialect.name == "sqlite" and connection.connection.driver_connection.in_transaction:
                    # The repository's SQLite engine has already opened a transaction.
                    # Obtain its write lock before the snapshot without changing any row.
                    connection.execute(update(inventory_units).where(false()).values(status=inventory_units.c.status))
                else:
                    begin_workflow_write(connection)
                self._assert_listing_owner(connection, order["listing_id"], inventory_id)
                before = {row["inventory_id"]: row for row in snapshot(connection)}
                if (self._saved(connection, order_number) or inventory_id not in before
                        or _unit_from_row(before[inventory_id]) != unit or connection.scalar(
                            select(app_sale_items.c.inventory_id).where(app_sale_items.c.inventory_id == inventory_id,
                            app_sale_items.c.released_at.is_(None)).limit(1))):
                    raise ValueError("The order or pair changed. Review again.")
                applied, conflicts = self.repository.apply_field_changes({inventory_id: changes}, source="stockx_order_review",
                    mark_sheet_pending=True, processed_order=order_number, connection=connection)
                if conflicts or applied != [inventory_id]:
                    raise ValueError("The pair changed. Review again.")
                connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == inventory_id)
                                   .values(sheet_sync_status="pending"))
                after = {row["inventory_id"]: row for row in snapshot(connection)}
                if ({key: row for key, row in before.items() if key != inventory_id} !=
                        {key: row for key, row in after.items() if key != inventory_id}):
                    raise RuntimeError("Unrelated inventory rows changed during order review.")
                expected = {**asdict(unit), **{change.field: change.new_value for change in changes}}
                saved_unit = asdict(_unit_from_row(after[inventory_id]))
                for field in ("sheet_pending_fields", "sheet_sync_status", "updated_at"):
                    saved_unit.pop(field)
                    expected.pop(field)
                if saved_unit != expected:
                    raise RuntimeError("The saved pair differs from the reviewed sale.")
                record_activity(connection, event_key=f"stockx-order-review:{order_number}", kind="sale.stockx",
                    status="completed", severity="info", title="StockX sale recorded",
                    summary=f"Order {order_number} linked to {inventory_id}.", action_url=f"/stock/{inventory_id}")
            self._mirror(sheet, before_sheet, position, inventory_id, changes, order_number)
            with self.engine.connect() as connection:
                return {"saved": self._saved(connection, order_number)}

    def _mirror(self, sheet, before, position, inventory_id, changes, order_number):
        fields = {change.field: change.new_value for change in changes}
        try:
            verify_purchase_rows_unchanged(before, sheet.get_all_values(), set())
            result = flush_pending(sheet, self.repository, [inventory_id])
            if result.error or set(result.written.get(inventory_id, ())) != set(fields):
                raise ValueError("The Sheet update is pending.")
            after = sheet.get_all_values()
            verify_purchase_rows_unchanged(before, after, {position})
            columns = resolve_sheet_columns(after[0], required=(*fields, "inventory_id"))
            row = after[position - 1]
            if (row[columns["inventory_id"] - 1].strip().upper() != inventory_id or any(
                    not shows_value(field, str(row[columns[field] - 1]), value) for field, value in fields.items())):
                raise ValueError("Verify the saved sale in the Sheet.")
            self.repository.mark_sheet_synced(inventory_id, position)
        except Exception:
            self.repository.add_sheet_pending(inventory_id, fields)
            self.repository.mark_sheet_sync_failed(inventory_id, "StockX sale saved. Verify the Sheet update.")
            with self.engine.begin() as connection:
                record_activity(connection, event_key=f"stockx-order-sheet:{order_number}", kind="manual.sheet_retry",
                    status="needs_review", severity="warning", title="StockX sale Sheet update pending",
                    summary=f"Sale saved for {inventory_id}. Verify the Sheet update.", action_url=f"/stock/{inventory_id}")
