"""Read-only, ID-based inventory browsing; never initialize or migrate a database."""
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
import re

from sqlalchemy import Integer, MetaData, Table, URL, and_, case, cast, create_engine, func, literal, or_, select


FIELDS = (
    "inventory_id", "product_name", "style_code", "size", "item_type", "location",
    "purchase_date", "price_paid", "total_cost", "status",
)
OPTIONAL_FIELDS = ("receipt_reference", "sheet_sync_status", "identity_hold", "platform", "sale_date")
SEARCH_FIELDS = ("inventory_id", "product_name", "style_code", "size", "location", "receipt_reference")
DETAIL_FIELDS = tuple(dict.fromkeys((*FIELDS, *OPTIONAL_FIELDS,
    "source_identifier", "stockx_product_id", "stockx_variant_id", "stockx_listing_id",
    "order_number", "payout", "sheet_row", "sheet_synced_at", "sheet_pending_fields",
    "created_at", "updated_at", "floor_override", "repricer_blocked", "repricer_block_reason")))


def validate_inventory_id(inventory_id):
    if (not isinstance(inventory_id, str) or len(inventory_id) > 100
            or not re.fullmatch(r"INV-(?:[0-9]{6}|[1-9][0-9]{6,})", inventory_id)
            or int(inventory_id[4:]) <= 0):
        raise ValueError("Use an exact inventory ID.")
    return inventory_id


def sqlite_reader(path: Path):
    path = Path(path).resolve(strict=True)
    # SQLite itself enforces read-only access, including on older schemas. In
    # particular do not use create_database_engine's BEGIN IMMEDIATE hook here.
    engine = create_engine(URL.create("sqlite+pysqlite", database=f"file:{path.as_posix()}",
                                     query={"mode": "ro", "uri": "true"}), pool_pre_ping=True)
    return InventoryBrowser(engine)


def money(value, *, allow_zero=False):
    if value is None or str(value).strip() in {"", "-", "N/A"}:
        return None
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0 or (amount == 0 and not allow_zero):
            return None
        rounded = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return format(rounded, ".2f") if allow_zero or rounded > 0 else None
    except (InvalidOperation, ValueError):
        return None


def _purchase_sort_date(column):
    """Normalize the two stored date formats, treating malformed dates as missing."""
    value = func.trim(column)
    iso = and_(func.length(value) == 10, func.substr(value, 5, 1) == "-", func.substr(value, 8, 1) == "-")
    us = and_(func.length(value) == 10, func.substr(value, 3, 1) == "/", func.substr(value, 6, 1) == "/")
    normalized = case((iso, value), (us, func.substr(value, 7, 4) + "-" + func.substr(value, 1, 2) + "-" + func.substr(value, 4, 2)), else_="")
    digits = func.replace(normalized, "-", "")
    for digit in "0123456789":
        digits = func.replace(digits, digit, "")
    numeric = and_(func.length(normalized) == 10, digits == "")
    # PostgreSQL must never cast malformed dates, regardless of WHERE evaluation order.
    year = cast(case((numeric, func.substr(normalized, 1, 4)), else_="0"), Integer)
    month = cast(case((numeric, func.substr(normalized, 6, 2)), else_="0"), Integer)
    day = cast(case((numeric, func.substr(normalized, 9, 2)), else_="0"), Integer)
    leap = and_(year % 4 == 0, or_(year % 100 != 0, year % 400 == 0))
    max_day = case((month == 2, case((leap, 29), else_=28)),
                   (month.in_((4, 6, 9, 11)), 30), else_=31)
    return case((and_(or_(iso, us), digits == "", year >= 1, month.between(1, 12), day.between(1, max_day)), normalized), else_="")


class InventoryBrowser:
    def __init__(self, engine):
        self.engine = engine

    def get(self, inventory_id):
        """Read one permanent identity, including optional marketplace links."""
        validate_inventory_id(inventory_id)
        with self._read() as connection:
            units = Table("inventory_units", MetaData(), autoload_with=connection)
            names = ("inventory_id", "product_name", "style_code", "size")
            if set(names) - set(units.c.keys()):
                raise RuntimeError("Inventory schema is incomplete; no data was changed.")
            columns = [units.c[name] for name in names]
            columns.extend(units.c[name] if name in units.c else literal(None).label(name)
                           for name in ("stockx_product_id", "stockx_variant_id"))
            row = connection.execute(select(*columns).where(units.c.inventory_id == inventory_id)).mappings().first()
            return dict(row) if row is not None else None

    def detail(self, inventory_id):
        """Read saved unit facts only, without a repository initializer or providers.

        Optional columns are reflected for older business schemas. Raw sync errors
        and legacy metadata are deliberately outside the public detail contract.
        """
        validate_inventory_id(inventory_id)
        with self._read() as connection:
            units = Table("inventory_units", MetaData(), autoload_with=connection)
            if set(FIELDS) - set(units.c.keys()):
                raise RuntimeError("Inventory schema is incomplete; no data was changed.")
            unavailable = [name for name in DETAIL_FIELDS if name not in units.c]
            columns = [units.c[name] if name in units.c else literal(None).label(name)
                       for name in DETAIL_FIELDS]
            row = connection.execute(select(*columns).where(
                units.c.inventory_id == inventory_id)).mappings().first()
        if row is None:
            return None
        unit = dict(row)
        for name in ("price_paid", "total_cost", "floor_override", "payout"):
            unit[name] = money(unit[name], allow_zero=name == "payout")
        unit["currency"] = "CAD"
        unit["cost_needs_review"] = unit["price_paid"] is None or unit["total_cost"] is None
        unit["unavailable_fields"] = unavailable
        return unit

    @contextmanager
    def _read(self):
        with self.engine.connect() as connection, connection.begin():
            if connection.dialect.name == "postgresql":
                connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            elif connection.dialect.name == "sqlite":
                connection.exec_driver_sql("PRAGMA query_only = ON")
                # sqlite3's legacy transaction mode does not BEGIN on SELECT.
                # Counts, filters and this page must share one read snapshot.
                if not connection.connection.driver_connection.in_transaction:
                    connection.exec_driver_sql("BEGIN")
            else:
                raise ValueError("Inventory browsing supports SQLite and PostgreSQL only.")
            yield connection

    def browse(self, *, query="", status="", after="", limit=50, view="all"):
        if (not isinstance(query, str) or len(query) > 200 or not isinstance(status, str)
                or len(status) > 100 or not isinstance(view, str) or view not in {"active", "all"}):
            raise ValueError("Use a search of up to 200 characters, one inventory status, and a valid view.")
        if not isinstance(after, str) or len(after) > 100 or isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("Invalid inventory page. Use 1 to 100 results.")
        query, status = query.strip(), status.strip()
        with self._read() as connection:
            # Reflection reads metadata only; it permits the first deployment to
            # read the old schema before receipt_reference has been migrated.
            units = Table("inventory_units", MetaData(), autoload_with=connection)
            if set(FIELDS) - set(units.c.keys()):
                raise RuntimeError("Inventory schema is incomplete; no data was changed.")
            filters = []
            if view == "active":
                filters.append(units.c.status.in_(("Inventory", "Consigned")))
            if query:
                pattern = "%" + query.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                filters.append(or_(*(func.lower(units.c[name]).like(pattern, escape="\\")
                                     for name in SEARCH_FIELDS if name in units.c)))
            if status:
                filters.append(units.c.status == status)
            total = connection.scalar(select(func.count()).select_from(units))
            matched = connection.scalar(select(func.count()).select_from(units).where(*filters))
            statuses = list(connection.scalars(select(units.c.status).distinct().order_by(units.c.status)))
            sort_date = _purchase_sort_date(units.c.purchase_date)
            if after:
                anchor = connection.execute(select(sort_date).where(units.c.inventory_id == after)).scalar_one_or_none()
                if anchor is None:
                    filters.append(literal(False))
                else:
                    filters.append(or_(sort_date < anchor, and_(sort_date == anchor, units.c.inventory_id < after)))
            columns = [units.c[name] for name in FIELDS]
            columns.extend(units.c[name] if name in units.c else literal(None).label(name) for name in OPTIONAL_FIELDS)
            rows = connection.execute(select(*columns).where(*filters).order_by(sort_date.desc(), units.c.inventory_id.desc()).limit(limit + 1)).mappings().all()
        result = []
        for row in rows[:limit]:
            unit = dict(row)
            unit["currency"] = "CAD"
            for name in ("price_paid", "total_cost"):
                unit[name] = money(unit[name])
            # Missing money remains missing; the UI must not display CAD 0.00.
            unit["cost_needs_review"] = unit["price_paid"] is None or unit["total_cost"] is None
            result.append(unit)
        return {"units": result, "total": total, "matched": matched, "statuses": statuses,
                "next_after": result[-1]["inventory_id"] if len(rows) > limit else None}
