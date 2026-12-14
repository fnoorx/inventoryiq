"""Database persistence for permanent physical inventory identities."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import InitVar, dataclass, fields
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

from sqlalchemy import bindparam, delete, insert, select, update
from sqlalchemy.exc import IntegrityError

from services.database import (
    advance_postgresql_sequence,
    create_database_engine,
    insert_ignoring_conflicts,
)
from services.database_schema import ensure_database_schema
from services.database_tables import (
    inventory_audit,
    inventory_id_sequence,
    inventory_units,
    label_scans,
    processed_stockx_orders,
)


ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATABASE_PATH = ROOT_DIR / "data" / "inventoryiq.db"
DATABASE_PATH_ENV_VAR = "INVENTORY_DATABASE_PATH"
INVENTORY_ID_PATTERN = re.compile(r"^INV-(\d{6}|[1-9]\d{6,})$")
# App request IDs are client-generated UUID4 hex, as elsewhere in the app.
APP_REQUEST_ID_PATTERN = re.compile(r"[0-9a-f]{32}\Z")

SYNC_PENDING = "pending"
SYNCED = "synced"
SYNC_FAILED = "retry_pending"
SALES_TAX_MULTIPLIER = Decimal("1.13")
SOLD_STATUS = "Sold"
DELETED_STATUS = "Deleted"
LIFECYCLE_PENDING_FIELDS = frozenset({"__delete__", "__restore__"})
# Mirrors label_scan_repository.SCAN_CANCELLED (that module imports this one).
CANCELLED_SCAN_STATE = "cancelled"
CENT = Decimal("0.01")
# Stored as Float columns; the code only ever sees them as Decimal cents.
FLOAT_MONEY_COLUMNS = frozenset({"price_paid", "total_cost"})
# Fields the bot changes in the database and then copies to the Sheet.
SHEET_SYNCED_FIELDS = frozenset(
    {"product_name", "status", "sale_date", "platform", "payout", "order_number", "stockx_listing_id"}
)

# Reuse the query definitions on repeat polls. Values and results are fresh.
PENDING_FIELDS_QUERY = select(inventory_units).where(inventory_units.c.sheet_pending_fields != "")
RECORDED_ORDERS_QUERY = select(inventory_units.c.order_number).where(
    inventory_units.c.order_number.in_(bindparam("numbers", expanding=True))
)


@dataclass(frozen=True)
class InventoryUnitInput:
    location: str
    purchase_date: str
    item_type: str
    style_code: str
    product_name: str
    size: str
    price_paid: Decimal | None = None
    total_cost: Decimal | None = None
    status: str = "Pending"
    source_identifier: str = ""
    stockx_product_id: str = ""
    stockx_variant_id: str = ""
    receipt_reference: str = ""
    cost: InitVar[float | None] = None

    def __post_init__(self, cost: float | None) -> None:
        subtotal = self.price_paid if self.price_paid is not None else cost
        if subtotal is None:
            raise ValueError("Price paid subtotal is required")
        subtotal = to_money(subtotal)
        # Every unit needs a real cost: $0 would make the repricer floor ~$0.
        if not subtotal > 0:
            raise ValueError("Price paid must be greater than $0")
        total = self.total_cost
        total = to_money(subtotal * SALES_TAX_MULTIPLIER if total is None else total)
        if not total > 0:
            raise ValueError("Total cost must be greater than $0")
        object.__setattr__(self, "price_paid", subtotal)
        object.__setattr__(self, "total_cost", total)


@dataclass(frozen=True)
class InventoryUnit:
    inventory_id: str
    location: str
    purchase_date: str
    item_type: str
    style_code: str
    product_name: str
    size: str
    price_paid: Decimal
    total_cost: Decimal
    status: str
    source_identifier: str
    stockx_product_id: str
    stockx_variant_id: str
    sheet_row: int | None
    sheet_sync_status: str
    sheet_sync_error: str | None
    source_message_id: str | None
    created_at: str
    updated_at: str
    sheet_synced_at: str | None
    floor_override: Decimal | None = None
    repricer_blocked: bool = False
    repricer_block_reason: str | None = None
    order_number: str | None = None
    stockx_listing_id: str | None = None
    sale_date: str | None = None
    payout: Decimal | None = None
    platform: str | None = None
    sheet_pending_fields: str | None = None
    identity_hold: str | None = None
    receipt_reference: str = ""
    app_request_id: str | None = None
    app_request_fingerprint: str | None = None

    @property
    def pending_sheet_fields(self) -> tuple[str, ...]:
        return split_fields(self.sheet_pending_fields)

    @property
    def cost(self) -> Decimal:
        """Compatibility alias for the old, ambiguous subtotal field."""
        return self.price_paid


class AppRequestConflict(ValueError):
    """An app request ID was reused with different details."""


def normalize_app_request_id(value: object) -> str:
    try:
        parsed = uuid.UUID(value) if isinstance(value, str) else None
    except ValueError:
        parsed = None
    if parsed is None or parsed.version != 4 or not APP_REQUEST_ID_PATTERN.fullmatch(value):
        raise ValueError("Use a new app request UUID.")
    return value


def request_fingerprint(details: dict) -> str:
    """Stable digest of a request's details, to tell a retry from a reused key."""
    text = json.dumps(details, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def unit_request_fingerprint(values: "InventoryUnitInput", sheet_row: int | None) -> str:
    details = {field.name: str(getattr(values, field.name)) for field in fields(values)}
    details["sheet_row"] = sheet_row
    return request_fingerprint(details)


def request_keys(
    source_message_id: object, app_request_id: object
) -> tuple[str | None, str | None]:
    """Return (message ID, app request ID); a request may use only one."""
    message_id = _optional_text(source_message_id)
    request_id = None if app_request_id is None else normalize_app_request_id(app_request_id)
    if message_id and request_id:
        raise ValueError("Use either a source message ID or an app request ID, not both.")
    return message_id, request_id


@dataclass(frozen=True)
class FieldChange:
    """One column change: ``old_value`` is the value as read from the database."""

    field: str
    old_value: object
    new_value: object


def resolve_database_path(database_path: str | Path | None = None) -> Path:
    return Path(database_path or os.getenv(DATABASE_PATH_ENV_VAR) or DEFAULT_DATABASE_PATH)


def is_valid_inventory_id(value: object) -> bool:
    match = INVENTORY_ID_PATTERN.fullmatch(str(value or "").strip().upper())
    return bool(match and int(match.group(1)) > 0)


class InventoryRepository:
    """Store inventory using the configured SQLAlchemy engine."""

    def __init__(self, database_path: str | Path | None = None):
        self.database_path = resolve_database_path(database_path)

        if database_path is not None or not os.getenv("DATABASE_URL", "").strip():
            ensure_database_schema(self.database_path)

        self.engine = create_database_engine(database_path=database_path)

    def create_unit(
        self,
        values: InventoryUnitInput,
        source_message_id: str | int | None = None,
        sheet_row: int | None = None,
        *,
        app_request_id: str | None = None,
    ) -> tuple[InventoryUnit, bool]:
        """Create one unit exactly once per source message or app request.

        The same key returns the existing unit (created=False). A reused app
        request ID with different details raises AppRequestConflict; the
        source-key path keeps its original return-existing behaviour.
        """
        message_id, request_id = request_keys(source_message_id, app_request_id)
        fingerprint = unit_request_fingerprint(values, sheet_row) if request_id else None
        if message_id:
            key = inventory_units.c.source_message_id == message_id
        elif request_id:
            key = inventory_units.c.app_request_id == request_id
        else:
            key = None
        now = utc_now()

        def existing_unit(row) -> InventoryUnit:
            if request_id and row["app_request_fingerprint"] != fingerprint:
                raise AppRequestConflict(
                    "This app request was already saved with different details."
                )
            return _unit_from_row(row)

        with self.engine.begin() as connection:
            if key is not None:
                existing = connection.execute(
                    select(inventory_units).where(key)
                ).mappings().first()

                if existing:
                    return existing_unit(existing), False

            try:
                # A savepoint lets a concurrent duplicate undo its ID allocation.
                with connection.begin_nested():
                    inventory_id = self._insert_new_unit(
                        connection, values, message_id, sheet_row, now,
                        app_request_id=request_id,
                        app_request_fingerprint=fingerprint,
                    )
            except IntegrityError:
                existing = (
                    connection.execute(
                        select(inventory_units).where(key)
                    ).mappings().first()
                    if key is not None
                    else None
                )
                if existing is None:
                    raise
                return existing_unit(existing), False

            row = connection.execute(
                select(inventory_units).where(
                    inventory_units.c.inventory_id == inventory_id
                )
            ).mappings().one()

        return _unit_from_row(row), True

    def _insert_new_unit(
        self,
        connection,
        values: InventoryUnitInput,
        message_id: str | None,
        sheet_row: int | None,
        now: str,
        *,
        app_request_id: str | None = None,
        app_request_fingerprint: str | None = None,
    ) -> str:
        sequence_number = connection.execute(
            insert(inventory_id_sequence)
            .values(allocated_at=now)
            .returning(inventory_id_sequence.c.sequence_number)
        ).scalar_one()

        inventory_id = format_inventory_id(sequence_number)

        connection.execute(
            insert(inventory_units).values(
                inventory_id=inventory_id,
                location=values.location,
                purchase_date=values.purchase_date,
                item_type=values.item_type,
                style_code=values.style_code,
                product_name=values.product_name,
                size=values.size,
                price_paid=float(values.price_paid),
                total_cost=float(values.total_cost),
                status=values.status,
                source_identifier=values.source_identifier,
                stockx_product_id=values.stockx_product_id,
                stockx_variant_id=values.stockx_variant_id,
                receipt_reference=values.receipt_reference,
                sheet_row=sheet_row,
                sheet_sync_status=SYNC_PENDING,
                source_message_id=message_id,
                app_request_id=app_request_id,
                app_request_fingerprint=app_request_fingerprint,
                created_at=now,
                updated_at=now,
            )
        )

        return inventory_id

    def import_unit(
        self,
        inventory_id: str,
        values: InventoryUnitInput,
        sheet_row: int,
    ) -> tuple[InventoryUnit, bool]:
        normalized_id = str(inventory_id).strip().upper()
        match = INVENTORY_ID_PATTERN.fullmatch(normalized_id)

        if not match or int(match.group(1)) < 1:
            raise ValueError(f"Malformed inventory ID: {inventory_id}")

        sequence_number = int(match.group(1))
        now = utc_now()

        with self.engine.begin() as connection:
            existing = connection.execute(
                select(inventory_units).where(
                    inventory_units.c.inventory_id == normalized_id
                )
            ).mappings().first()

            if existing:
                return _unit_from_row(existing), False

            allocation = connection.execute(
                insert_ignoring_conflicts(connection, inventory_id_sequence).values(
                    sequence_number=sequence_number,
                    allocated_at=now,
                )
            ).first()

            if allocation is None:
                # A concurrent import may have just claimed this ID for the same unit.
                existing = connection.execute(
                    select(inventory_units).where(
                        inventory_units.c.inventory_id == normalized_id
                    )
                ).mappings().first()
                if existing:
                    return _unit_from_row(existing), False
                raise ValueError(
                    f"Inventory ID was already allocated: {normalized_id}"
                )

            connection.execute(
                insert(inventory_units).values(
                    inventory_id=normalized_id,
                    location=values.location,
                    purchase_date=values.purchase_date,
                    item_type=values.item_type,
                    style_code=values.style_code,
                    product_name=values.product_name,
                    size=values.size,
                    price_paid=float(values.price_paid),
                    total_cost=float(values.total_cost),
                    status=values.status,
                    source_identifier=values.source_identifier,
                    stockx_product_id=values.stockx_product_id,
                    stockx_variant_id=values.stockx_variant_id,
                    receipt_reference=values.receipt_reference,
                    sheet_row=sheet_row,
                    sheet_sync_status=SYNCED,
                    created_at=now,
                    updated_at=now,
                    sheet_synced_at=now,
                )
            )

            advance_postgresql_sequence(connection, sequence_number)

            row = connection.execute(
                select(inventory_units).where(
                    inventory_units.c.inventory_id == normalized_id
                )
            ).mappings().one()

        return _unit_from_row(row), True

    def get(self, inventory_id: str) -> InventoryUnit | None:
        statement = select(inventory_units).where(
            inventory_units.c.inventory_id == str(inventory_id).strip().upper()
        )

        with self.engine.connect() as connection:
            row = connection.execute(statement).mappings().first()

        return _unit_from_row(row) if row else None

    def list_units(self) -> list[InventoryUnit]:
        return self._read_units(select(inventory_units))

    def _read_units(self, statement) -> list[InventoryUnit]:
        with self.engine.connect() as connection:
            rows = connection.execute(statement.order_by(inventory_units.c.inventory_id))
            return [_unit_from_row(row) for row in rows.mappings()]

    def synced_sheet_rows(self) -> dict[str, int]:
        """Only fully synced IDs can skip the placement update in backfill."""
        c = inventory_units.c
        statement = select(c.inventory_id, c.sheet_row).where(
            c.sheet_sync_status == SYNCED, c.sheet_sync_error.is_(None),
            c.sheet_synced_at.is_not(None), c.sheet_row.is_not(None),
        )
        with self.engine.connect() as connection:
            return {key: row for key, row in connection.execute(statement)}

    def sheet_links(self) -> list[tuple[str, str | None, str | None]]:
        """The bot-owned Sheet columns, excluding units on identity hold."""
        c = inventory_units.c
        statement = select(c.inventory_id, c.stockx_listing_id, c.order_number,
                           c.status, c.sheet_pending_fields).where(
            c.identity_hold.is_(None) | (c.identity_hold == "")
        )
        with self.engine.connect() as connection:
            return [
                (inventory_id, listing_id, order_number)
                for inventory_id, listing_id, order_number, status, pending in connection.execute(statement)
                if status.strip().lower() != "deleted"
                and not set(split_fields(pending)) & {"__delete__", "__restore__"}
            ]

    def list_pending_fields(self) -> list[InventoryUnit]:
        return self._read_units(PENDING_FIELDS_QUERY)

    def recorded_orders(self, numbers: set[str]) -> set[str]:
        with self.engine.connect() as connection:
            return set(connection.scalars(RECORDED_ORDERS_QUERY, {"numbers": list(numbers)}))

    def list_units_without_order(self) -> list[InventoryUnit]:
        number = inventory_units.c.order_number
        return self._read_units(select(inventory_units).where(number.is_(None) | (number == "")))

    def list_listing_candidates(self, active_ids: set[str]) -> list[InventoryUnit]:
        """Skip historical sales unless their listing is still active (a warning)."""
        if len(active_ids) > 900:  # Stay within older SQLite parameter limits.
            return self.list_units()
        c = inventory_units.c
        return self._read_units(select(inventory_units).where(
            (c.status != SOLD_STATUS) | c.stockx_listing_id.in_(active_ids)
        ))

    def apply_field_changes(
        self,
        changes_by_id: dict[str, list[FieldChange]],
        *,
        source: str,
        mark_sheet_pending: bool = False,
        processed_order: str | None = None,
        connection=None,
    ) -> tuple[list[str], list[str]]:
        """Apply changes and their audit rows in one transaction.

        A unit whose current values no longer match each change's ``old_value``
        was modified since the changes were computed, so it is left untouched
        and returned as a conflict.

        ``mark_sheet_pending`` records the changed Sheet fields as waiting to be
        written to the Sheet, in the same transaction, so a failed Sheet write
        is retried later. ``processed_order`` is marked processed in the same
        transaction too (a recorded sale).
        """

        applied: list[str] = []
        conflicts: list[str] = []
        now = utc_now()

        with (self.engine.begin() if connection is None else nullcontext(connection)) as connection:
            for inventory_id, changes in changes_by_id.items():
                if not changes:
                    continue
                current = connection.execute(
                    select(inventory_units).where(
                        inventory_units.c.inventory_id == inventory_id
                    )
                ).mappings().first()
                # Compare as the code sees values (Decimal cents), not raw floats.
                current_unit = _unit_from_row(current) if current is not None else None
                if current_unit is None or current_unit.status.strip().lower() == DELETED_STATUS.lower() or (
                    set(current_unit.pending_sheet_fields) & LIFECYCLE_PENDING_FIELDS
                ) or any(
                    getattr(current_unit, change.field) != change.old_value
                    for change in changes
                ):
                    conflicts.append(inventory_id)
                    continue

                values = {
                    change.field: to_storage(change.field, change.new_value)
                    for change in changes
                }
                if mark_sheet_pending:
                    sheet_fields = {c.field for c in changes} & SHEET_SYNCED_FIELDS
                    if sheet_fields:
                        values["sheet_pending_fields"] = join_fields(
                            set(current_unit.pending_sheet_fields) | sheet_fields
                        )
                connection.execute(
                    update(inventory_units)
                    .where(inventory_units.c.inventory_id == inventory_id)
                    .values(**values, updated_at=now)
                )
                connection.execute(
                    insert(inventory_audit),
                    [
                        {
                            "audit_id": uuid.uuid4().hex,
                            "inventory_id": inventory_id,
                            "field": change.field,
                            "old_value": audit_text(change.old_value),
                            "new_value": audit_text(change.new_value),
                            "source": source,
                            "changed_at": now,
                        }
                        for change in changes
                    ],
                )
                applied.append(inventory_id)

            # Only a sale that was saved counts as processed; a conflict is retried.
            if processed_order and applied and not conflicts:
                connection.execute(
                    insert_ignoring_conflicts(connection, processed_stockx_orders).values(
                        order_number=processed_order
                    )
                )

        return applied, conflicts

    def add_sheet_pending(self, inventory_id: str, fields) -> None:
        """Queue fields to be rewritten into the Sheet from the database."""

        normalized_id = str(inventory_id).strip().upper()
        with self.engine.begin() as connection:
            row = connection.execute(
                select(inventory_units).where(inventory_units.c.inventory_id == normalized_id)
            ).mappings().first()
            if row is None:
                return
            unit = _unit_from_row(row)
            pending = join_fields(set(unit.pending_sheet_fields) | (set(fields) & SHEET_SYNCED_FIELDS))
            if pending != unit.sheet_pending_fields:
                connection.execute(
                    update(inventory_units)
                    .where(inventory_units.c.inventory_id == normalized_id)
                    .values(sheet_pending_fields=pending)
                )

    def clear_sheet_pending(self, inventory_id: str, written: dict[str, object]) -> None:
        """Drop fields the Sheet now holds. A field the database changed again
        since it was written stays pending, so the newer value is written too."""

        normalized_id = str(inventory_id).strip().upper()
        with self.engine.begin() as connection:
            row = connection.execute(
                select(inventory_units).where(inventory_units.c.inventory_id == normalized_id)
            ).mappings().first()
            if row is None:
                return
            unit = _unit_from_row(row)
            remaining = [
                name
                for name in unit.pending_sheet_fields
                if name not in written or getattr(unit, name) != written[name]
            ]
            if join_fields(remaining) != unit.sheet_pending_fields:
                connection.execute(
                    update(inventory_units)
                    .where(inventory_units.c.inventory_id == normalized_id)
                    .values(sheet_pending_fields=join_fields(remaining))
                )

    def delete_unit(self, inventory_id: str) -> InventoryUnit:
        """Permanently delete a unit added by mistake, with its audit history.

        Its ID allocation is kept, so the number is never reused. A label scan
        linked to it is unlinked and cancelled so no link points at nothing.
        """

        normalized_id = str(inventory_id).strip().upper()
        with self.engine.begin() as connection:
            row = connection.execute(
                select(inventory_units).where(inventory_units.c.inventory_id == normalized_id)
            ).mappings().first()
            if row is None:
                raise KeyError(f"Inventory item was not found: {normalized_id}")
            unit = _unit_from_row(row)
            if unit.status.strip().lower() == SOLD_STATUS.lower():
                raise ValueError(f"`{normalized_id}` is Sold and cannot be removed.")
            if unit.status.strip().lower() == DELETED_STATUS.lower() or set(unit.pending_sheet_fields) & LIFECYCLE_PENDING_FIELDS:
                raise ValueError("Use the reviewed Restore action; this unit's history is retained.")

            connection.execute(
                update(label_scans)
                .where(label_scans.c.linked_inventory_id == normalized_id)
                .values(
                    linked_inventory_id=None,
                    state=CANCELLED_SCAN_STATE,
                    updated_at=utc_now(),
                )
            )
            connection.execute(
                delete(inventory_audit).where(inventory_audit.c.inventory_id == normalized_id)
            )
            connection.execute(
                delete(inventory_units).where(inventory_units.c.inventory_id == normalized_id)
            )
        return unit

    def record_sale_order(self, inventory_id: str, order_number: str) -> bool:
        """Save the StockX order that sold a unit. False if it cannot be saved.

        A unit already linked to a different order, or an order already on
        another unit, is left as it is rather than overwritten.
        """

        normalized_id = str(inventory_id).strip().upper()
        number = str(order_number).strip()
        unit = self.get(normalized_id)
        if unit is None or not number:
            return False
        if unit.order_number:
            return unit.order_number == number
        try:
            applied, _ = self.apply_field_changes(
                {normalized_id: [FieldChange("order_number", None, number)]},
                source="stockx_sync",
            )
        except IntegrityError:
            return False
        return applied == [normalized_id]

    def list_audit(self, inventory_id: str | None = None) -> list[dict]:
        statement = select(inventory_audit).order_by(
            inventory_audit.c.changed_at,
            inventory_audit.c.inventory_id,
            inventory_audit.c.field,
        )
        if inventory_id:
            statement = statement.where(
                inventory_audit.c.inventory_id == str(inventory_id).strip().upper()
            )

        with self.engine.connect() as connection:
            return [dict(row) for row in connection.execute(statement).mappings()]

    def list_retry_pending(self) -> list[InventoryUnit]:
        return self._read_units(select(inventory_units).where(inventory_units.c.sheet_sync_status != SYNCED))

    def mark_sheet_synced(
        self,
        inventory_id: str,
        sheet_row: int,
    ) -> InventoryUnit:
        now = utc_now()
        self._update(
            inventory_id,
            sheet_row=sheet_row,
            sheet_sync_status=SYNCED,
            sheet_sync_error=None,
            sheet_synced_at=now,
            updated_at=now,
        )
        return self._get_required(inventory_id)

    def update_costs_from_sheet(
        self,
        inventory_id: str,
        price_paid: float,
        total_cost: float,
        sheet_row: int,
    ) -> InventoryUnit:
        self._update(
            inventory_id,
            price_paid=float(price_paid),
            total_cost=float(total_cost),
            sheet_row=sheet_row,
            updated_at=utc_now(),
        )
        return self._get_required(inventory_id)

    def mark_sheet_sync_failed(
        self,
        inventory_id: str,
        error: object,
    ) -> InventoryUnit:
        self._update(
            inventory_id,
            sheet_sync_status=SYNC_FAILED,
            sheet_sync_error=str(error)[:2000],
            updated_at=utc_now(),
        )
        return self._get_required(inventory_id)

    def update_status_and_sheet_row(
        self,
        inventory_id: str,
        status: str,
        sheet_row: int,
    ) -> InventoryUnit | None:
        normalized_id = str(inventory_id).strip().upper()

        with self.engine.begin() as connection:
            connection.execute(
                update(inventory_units)
                .where(inventory_units.c.inventory_id == normalized_id)
                .values(
                    status=status,
                    sheet_row=sheet_row,
                    updated_at=utc_now(),
                )
            )

        return self.get(normalized_id)

    def _update(self, inventory_id: str, **values: object) -> None:
        normalized_id = str(inventory_id).strip().upper()

        with self.engine.begin() as connection:
            result = connection.execute(
                update(inventory_units)
                .where(inventory_units.c.inventory_id == normalized_id)
                .values(**values)
            )

            if result.rowcount != 1:
                raise KeyError(
                    f"Inventory item was not found: {normalized_id}"
                )

    def _get_required(self, inventory_id: str) -> InventoryUnit:
        item = self.get(inventory_id)
        if item is None:
            raise KeyError(f"Inventory item was not found: {inventory_id}")
        return item


def format_inventory_id(sequence_number: int) -> str:
    return f"INV-{sequence_number:06d}"


def calculate_total_cost(price_paid: float) -> float:
    value = Decimal(str(price_paid)) * SALES_TAX_MULTIPLIER
    return float(value.quantize(CENT, rounding=ROUND_HALF_UP))


def to_money(value) -> Decimal:
    """Exact cents. Floats go through ``str`` so 79.08 stays 79.08, not 79.0799..."""
    amount = value if isinstance(value, Decimal) else Decimal(str(value))
    if not amount.is_finite():
        raise ValueError(f"{value!r} is not a valid amount")
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def to_storage(field: str, value: object) -> object:
    """Convert a Decimal for the legacy Float money columns at the DB boundary."""
    if field in FLOAT_MONEY_COLUMNS and isinstance(value, Decimal):
        return float(value)
    return value


def audit_text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        # Legacy float money columns: record the cent value, not float noise.
        return str(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    return str(value)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _optional_text(value: object) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def _unit_from_row(row) -> InventoryUnit:
    values = dict(row)
    for name in FLOAT_MONEY_COLUMNS:
        values[name] = to_money(values[name])
    for name in ("floor_override", "payout"):
        if values.get(name) is not None:
            values[name] = to_money(values[name])
    return InventoryUnit(**values)


def split_fields(value: str | None) -> tuple[str, ...]:
    return tuple(name for name in (value or "").split(",") if name)


def join_fields(names) -> str | None:
    """Sorted, de-duplicated, comma-separated; None when empty."""
    return ",".join(sorted(set(names))) or None
