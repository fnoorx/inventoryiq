"""Reviewed, idempotent inventory intake without Sheet side effects."""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
import uuid

from sqlalchemy import func, insert, select

from services.barcode_decoder import validate_gtin_check_digit
from services.database_tables import inventory_units, phone_intake_batches
from services.inventory_repository import InventoryRepository, InventoryUnitInput, utc_now
from services.purchase_tax import suggested_tax, tax_total
from utils.size_normalization import normalize_size
from utils.stockx_identity import split_market_style_codes


class IntakeConflict(ValueError):
    pass


BATCH_LIMIT = 100


def serialized(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def fingerprint(value):
    return hashlib.sha256(serialized(value).encode()).hexdigest()


def clean_text(body, name, *, required=True, limit=240):
    value = body.get(name, "")
    if not isinstance(value, str) or len(value.strip()) > limit or any(ord(c) < 32 for c in value):
        raise ValueError(f"Invalid {name.replace('_', ' ')}.")
    value = value.strip()
    if required and value.upper() in {"", "-", "N/A", "NA", "NONE", "NULL", "—"}:
        raise ValueError(f"Enter {name.replace('_', ' ')}.")
    return value


def normalize_purchase(body):
    if not isinstance(body, dict):
        raise ValueError("Send one reviewed purchase.")
    allowed = {"request_id", "product_name", "style_code", "size", "size_system", "item_type",
               "retailer", "location", "purchase_date", "price_paid", "total_cost", "currency",
               "quantity", "gtin", "stockx_product_id", "stockx_variant_id", "receipt_reference",
               "tax_mode", "cost_mode", "tax_rate", "tax_amount", "tax_reason"}
    if set(body) - allowed:
        raise ValueError("Unexpected purchase fields.")
    result = {name: clean_text(body, name) for name in (
        "product_name", "style_code", "size", "item_type", "retailer", "location", "purchase_date", "currency",
    )}
    for name in ("size_system", "gtin", "stockx_product_id", "stockx_variant_id", "receipt_reference"):
        result[name] = clean_text(body, name, required=False)
    request_id = clean_text(body, "request_id")
    try:
        result["request_id"] = str(uuid.UUID(request_id))
    except ValueError:
        raise ValueError("Start a new purchase to generate its request ID.") from None
    try:
        parsed = date.fromisoformat(result["purchase_date"])
        if parsed.isoformat() != result["purchase_date"]:
            raise ValueError()
    except ValueError:
        raise ValueError("Use a purchase date in YYYY-MM-DD format.") from None
    if result["item_type"] not in {"Footwear", "Apparel", "Accessory"}:
        raise ValueError("Choose Footwear, Apparel, or Accessory.")
    if result["currency"] != "CAD":
        raise ValueError("This intake currently accepts CAD only; no exchange rate is inferred.")
    quantity = body.get("quantity")
    if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= 20:
        raise ValueError("Enter a quantity from 1 to 20 of this exact product and size.")
    result["quantity"] = quantity
    automatic = "tax_mode" in body
    if automatic:
        if body.get("tax_mode") not in {"auto", "hst", "gst"} or body.get("cost_mode") not in {"auto", "manual"}:
            raise ValueError("Choose automatic tax, 13% HST, or 5% GST and a reviewed final cost.")
        result["tax_mode"] = body["tax_mode"]
        result["cost_mode"] = body["cost_mode"]
    for field in ("price_paid", "total_cost"):
        if field == "total_cost" and automatic and result["cost_mode"] == "auto":
            rate, reason = suggested_tax(result["item_type"], result["size"], result["size_system"], result["product_name"])
            if result["tax_mode"] != "auto":
                rate = 5 if result["tax_mode"] == "gst" else 13
            _, total = tax_total(Decimal(result["price_paid"]), rate)
            result["total_cost"] = format(total, ".2f")
            continue
        value = body.get(field)
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,2})?", value):
            raise ValueError(f"Enter {field.replace('_', ' ')} per pair with at most two decimal places.")
        try:
            amount = Decimal(value)
        except InvalidOperation:
            raise ValueError("Enter valid purchase amounts.") from None
        if not amount.is_finite() or amount <= 0:
            raise ValueError("Purchase amounts must be greater than zero.")
        result[field] = format(amount.quantize(Decimal("0.01")), ".2f")
    if automatic:
        rate, reason = suggested_tax(result["item_type"], result["size"], result["size_system"], result["product_name"])
        if result["tax_mode"] != "auto":
            rate = 5 if result["tax_mode"] == "gst" else 13
            reason = "Tax rate selected by operator."
        tax, _ = tax_total(Decimal(result["price_paid"]), rate)
        result.update(tax_rate=str(rate), tax_amount=format(tax, ".2f"), tax_reason=reason)
    gtin = result["gtin"]
    if gtin and (not re.fullmatch(r"(?:[0-9]{8}|[0-9]{12,14})", gtin) or not validate_gtin_check_digit(gtin)):
        raise ValueError("The barcode must have a valid UPC/EAN checksum, or be left blank for manual entry.")
    for field in ("stockx_product_id", "stockx_variant_id"):
        if result[field]:
            try:
                result[field] = str(uuid.UUID(result[field]))
            except ValueError:
                raise ValueError("Invalid StockX catalog ID; use manual entry instead.") from None
    if bool(result["stockx_product_id"]) != bool(result["stockx_variant_id"]):
        raise ValueError("Supply both StockX catalog IDs, or neither for manual entry.")
    return result


def normalize_batch(body):
    shared_fields = {"request_id", "location", "retailer", "purchase_date", "price_paid"}
    if not isinstance(body, dict) or set(body) not in (shared_fields | {"items"}, {"request_id", "items"}):
        raise ValueError("Send the shared purchase details and the scanned pairs.")
    items = body["items"]
    if not isinstance(items, list) or not 1 <= len(items) <= BATCH_LIMIT:
        raise ValueError(f"Scan or enter 1 to {BATCH_LIMIT} pairs.")
    shared = {key: body[key] for key in shared_fields if key in body}
    # Validate the shared price even when every row contains an override.
    price = shared.get("price_paid")
    if "price_paid" in shared and (
            not isinstance(price, str) or not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,2})?", price) or Decimal(price) <= 0):
        raise ValueError("Enter a shared price per pair before tax.")
    rows = []
    allowed = {"product_name", "style_code", "size", "size_system", "item_type", "quantity",
               "gtin", "stockx_product_id", "stockx_variant_id", "price_paid", "total_cost"}
    if set(shared) == {"request_id"}:
        allowed |= {"location", "retailer", "purchase_date"}
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict) or set(item) - allowed:
            raise ValueError(f"Row {index} has unexpected details.")
        quantity = item.get("quantity")
        if type(quantity) is not int or not 1 <= quantity <= BATCH_LIMIT:
            raise ValueError(f"Row {index} needs a quantity from 1 to {BATCH_LIMIT}.")
        try:
            row = normalize_purchase({
                **shared, **item, "currency": "CAD", "tax_mode": "auto",
                "quantity": min(quantity, 20),
                "cost_mode": "manual" if "total_cost" in item else "auto",
            })
            rows.append({**row, "quantity": quantity})
        except ValueError as exc:
            raise ValueError(f"Row {index}: {exc}") from None
    if sum(row["quantity"] for row in rows) > BATCH_LIMIT:
        raise ValueError(f"Save up to {BATCH_LIMIT} pairs in one batch.")
    return {"request_id": rows[0]["request_id"], "items": rows}


def purchase_rows(purchase):
    return purchase["items"] if "items" in purchase else [purchase]


def snapshot(connection):
    return [dict(row) for row in connection.execute(
        select(inventory_units).order_by(inventory_units.c.inventory_id)
    ).mappings()]


def purchase_size_key(purchase):
    size = normalize_size(purchase["size"])
    system = " ".join(purchase.get("size_system", "").upper().split())
    if re.fullmatch(r"\d+(?:\.\d+)?", size):
        if system in {"US W", "US WOMEN", "US WOMENS", "US WOMEN'S"}:
            return size + "W"
        if system in {"US Y", "US YOUTH", "US GS", "US KIDS", "US CHILDREN"}:
            return size + "Y"
        if system not in {"", "US", "US M", "US MEN", "US MENS", "US MEN'S"}:
            return system + ":" + size
    return size


def possible_duplicates(rows, purchase):
    if "items" in purchase:
        return sorted({inventory_id for item in purchase_rows(purchase)
                       for inventory_id in possible_duplicates(rows, item)})
    styles = set(split_market_style_codes(purchase["style_code"]))
    size = purchase_size_key(purchase)
    return [row["inventory_id"] for row in rows if (
        (styles and styles.intersection(split_market_style_codes(row["style_code"]))
         and size and normalize_size(row["size"]) == size)
        or (purchase["gtin"] and str(row["source_identifier"]).isdigit()
            and str(row["source_identifier"]).zfill(14) == purchase["gtin"].zfill(14))
        or (purchase["stockx_variant_id"] and row["stockx_variant_id"] == purchase["stockx_variant_id"])
    )]


class PhoneInventoryRepository(InventoryRepository):
    """Uses the bot's physical-unit allocator, with atomic batch receipts."""

    @classmethod
    def for_engine(cls, engine):
        """Bind to an already-configured shared engine; no schema or URL lookup."""
        repository = cls.__new__(cls)
        repository.engine, repository.database_path = engine, None
        return repository

    def purchase_sources(self):
        return list(self.purchase_source_counts())

    def purchase_source_counts(self):
        with self.engine.connect() as connection:
            rows = connection.execute(select(inventory_units.c.location, func.count()).group_by(inventory_units.c.location))
            return {source: count for source, count in rows if source.strip()}

    def review(self, purchase):
        with self.engine.connect() as connection:
            existing = self._existing(connection, purchase)
            rows = snapshot(connection)
        items = purchase_rows(purchase)
        return {
            "purchase": purchase, "snapshot": fingerprint(rows),
            "possible_duplicates": possible_duplicates(rows, purchase),
            "existing_ids": existing,
            "batch_price_paid": format(sum(Decimal(item["price_paid"]) * item["quantity"] for item in items), ".2f"),
            "batch_total_cost": format(sum(Decimal(item["total_cost"]) * item["quantity"] for item in items), ".2f"),
        }

    def _existing(self, connection, purchase):
        batch = connection.execute(select(phone_intake_batches).where(
            phone_intake_batches.c.request_id == purchase["request_id"]
        )).mappings().first()
        if batch is None:
            return []
        if batch["payload_json"] != serialized(purchase):
            raise IntakeConflict("This request was already saved with different details. Start a new purchase.")
        return json.loads(batch["inventory_ids_json"])

    def confirm(self, purchase, expected_snapshot, *, acknowledge_duplicates=False):
        with self.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.exec_driver_sql("LOCK TABLE inventory_units IN SHARE ROW EXCLUSIVE MODE")
            # Retry after a lost response returns the original IDs, even if
            # another purchase has since changed the inventory snapshot.
            existing = self._existing(connection, purchase)
            if existing:
                return existing, False
            before = snapshot(connection)
            if fingerprint(before) != expected_snapshot:
                raise IntakeConflict("Inventory changed since review. Review again before saving.")
            if possible_duplicates(before, purchase) and not acknowledge_duplicates:
                raise IntakeConflict("Review the existing pairs and confirm these are additional physical units.")
            now = utc_now()
            # Deliberately use the shared allocator inside this transaction:
            # units, request receipt and snapshots either all commit or roll back.
            ids = []
            for item in purchase_rows(purchase):
                values = InventoryUnitInput(
                    location=item["location"], purchase_date=date.fromisoformat(item["purchase_date"]).strftime("%m/%d/%Y"),
                    item_type=item["item_type"], style_code=item["style_code"],
                    product_name=item["product_name"], size=item["size"],
                    price_paid=Decimal(item["price_paid"]), total_cost=Decimal(item["total_cost"]),
                    status="Inventory",
                    source_identifier=item["gtin"] or item["style_code"],
                    stockx_product_id=item["stockx_product_id"], stockx_variant_id=item["stockx_variant_id"],
                    receipt_reference=item["receipt_reference"],
                )
                ids.extend(self._insert_new_unit(connection, values, None, None, now)
                           for _ in range(item["quantity"]))
            after = snapshot(connection)
            old_by_id = {row["inventory_id"]: row for row in before}
            new_by_id = {row["inventory_id"]: row for row in after}
            if any(new_by_id.get(key) != value for key, value in old_by_id.items()) or set(new_by_id) - set(old_by_id) != set(ids):
                raise RuntimeError("Inventory verification failed; purchase was rolled back.")
            connection.execute(insert(phone_intake_batches).values(
                request_id=purchase["request_id"], payload_json=serialized(purchase),
                inventory_ids_json=serialized(ids), before_snapshot_json=serialized(before),
                after_snapshot_json=serialized(after), created_at=now,
            ))
        return ids, True

    def phone_units(self):
        with self.engine.connect() as connection:
            batches = connection.execute(select(phone_intake_batches).order_by(
                phone_intake_batches.c.created_at.desc(), phone_intake_batches.c.request_id
            )).mappings().all()
            units = {row["inventory_id"]: row for row in snapshot(connection)}
        result = []
        for batch in batches:
            ids = json.loads(batch["inventory_ids_json"])
            payload = json.loads(batch["payload_json"])
            by_unit = ((item for item in payload["items"] for _ in range(item["quantity"]))
                       if "items" in payload else (payload for _ in ids))
            for inventory_id, purchase in zip(ids, by_unit, strict=True):
                row = units.get(inventory_id)
                if row:
                    result.append({**purchase, "inventory_id": inventory_id,
                                   "product_name": row["product_name"], "style_code": row["style_code"],
                                   "size": row["size"], "location": row["location"],
                                   "receipt_reference": row["receipt_reference"],
                                   "price_paid": format(Decimal(str(row["price_paid"])).quantize(Decimal("0.01")), ".2f"),
                                   "total_cost": format(Decimal(str(row["total_cost"])).quantize(Decimal("0.01")), ".2f"),
                                   "status": row["status"], "created_at": row["created_at"]})
        return result
