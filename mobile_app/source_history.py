"""Bounded source research records in explicitly selected backend storage."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit, urlunsplit

from sqlalchemy import func, insert, select, update

from services.database_config import DEFAULT_SQLITE_PATH
from services.database_tables import source_scan_history as history_table


MAX_RECORDS = 1000
MAX_ROWS = 200
MAX_PAYLOAD_BYTES = 512_000
SOURCES = {"launch", "brand_catalogue"}
FAILURE_MESSAGE = "The source scan failed. Retry later."
INTERRUPTED_MESSAGE = "This scan did not save a completed result. Review it before starting another scan."
_PRIVATE = re.compile(r"@|https?://|bearer|authorization|password|secret|token|cookie|credential", re.I)
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._/-]{0,79}\Z")


def _text(value, limit=180):
    if not isinstance(value, str) or len(value) > limit or _PRIVATE.search(value):
        return None
    return value if all(ord(char) >= 32 for char in value) else None


def _identifier(value):
    value = _text(value, 80)
    return value if value and _IDENTIFIER.fullmatch(value) else None


def _money(value):
    if value is None or isinstance(value, (bool, float)) or not isinstance(value, (str, int, Decimal)):
        return None
    raw = str(value)
    if not re.fullmatch(r"\d{1,9}(?:\.\d{1,2})?", raw):
        return None
    try:
        amount = Decimal(raw)
        return format(amount, ".2f") if amount.is_finite() else None
    except InvalidOperation:
        return None


def _url(value, *, image=False):
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parsed = urlsplit(value)
        hosts = {"store.example.test", "www.store.example.test", "stockx.com", "www.stockx.com"}
        if image:
            hosts = {"static.store.example.test", "images.stockx.com"}
        if (parsed.scheme != "https" or parsed.hostname not in hosts or parsed.username
                or parsed.password or parsed.port not in (None, 443)
                or _PRIVATE.search(unquote(parsed.path))):
            return None
        # Provider query strings and fragments can carry session capabilities.
        return urlunsplit(("https", parsed.hostname, parsed.path, "", ""))
    except ValueError:
        return None


def sanitize_result(result, source):
    """Keep typed product fields only; never retain provider envelopes/errors.

    Source-only results cannot acquire profitability from arbitrary row fields.
    Oversized profitable results are marked unavailable, so ranking never uses
    a silently truncated candidate set. No missing amount becomes zero.
    """
    profitable = result.get("profitability_available") is not False and "candidates" in result
    key = "candidates" if profitable else "items"
    rows = result.get(key, [])
    if not isinstance(rows, list):
        raise ValueError("Source scan returned an invalid product list.")
    output = {"source": source, "profitability_available": profitable,
              "truncated_count": max(0, len(rows) - MAX_ROWS)}
    for field in ("excluded_count", "scanned_style_codes", "skipped_missing_price"):
        value = result.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 1_000_000:
            output[field] = value
    cleaned = []
    for row in rows[:MAX_ROWS]:
        if not isinstance(row, dict):
            continue
        item = {"source": source, "name": _text(row.get("name")) or "Unknown Brand product",
                "category": row.get("category") if row.get("category") in {"footwear", "apparel"} else None,
                "style_codes": [], "change_type": None,
                "url": _url(row.get("url")), "image_url": _url(row.get("image_url"), image=True)}
        styles = row.get("style_codes")
        if isinstance(styles, list):
            item["style_codes"] = [code for value in styles[:10] if (code := _identifier(value))]
        for field in ("listed_price_cad", "checkout_price_cad"):
            item[field] = _money(row.get(field))
        sizes = row.get("available_sizes")
        if isinstance(sizes, list):
            item["available_sizes"] = [size for value in sizes[:100] if (size := _identifier(value))]
        if profitable:
            for field in ("product_id", "size"):
                item[field] = _identifier(row.get(field))
            for field in ("seller_payout_cad", "profit_cad", "market_average_cad", "market_highest_bid_cad"):
                item[field] = _money(row.get(field))
            item["stockx_url"] = _url(row.get("stockx_url"))
            item["highlight"] = row.get("highlight") is True
            item["highlight_reason"] = row.get("highlight_reason") if row.get("highlight_reason") in {"avg sale", "highest bid"} else None
        cleaned.append(item)
    output[key] = cleaned
    if profitable and output["truncated_count"]:
        output["profitability_available"] = False
        output["items"] = output.pop("candidates")
    if profitable and source == "launch" and not output["truncated_count"]:
        from mobile_app.launch_budget import rank_launch_result
        output = {**rank_launch_result(output), "truncated_count": 0}
    return output


class IsolatedSourceHistory:
    """No implicit DB selection, migration, deletion or production support.

    Capacity is a hard bound: existing records stay intact when full. Starting
    a new scan requires room before its runner executes. A new instance reads
    unfinished claims as interrupted, without replaying work or rewriting them.
    """

    def __init__(self, engine, *, scope, test_database_path, activity_recorder=None):
        if scope != "isolated_test" or not test_database_path:
            raise ValueError("Source history requires an explicit isolated_test database.")
        path = Path(test_database_path).resolve()
        default = DEFAULT_SQLITE_PATH.resolve()
        is_default = path == default or (path.exists() and default.exists() and path.samefile(default))
        if (engine.dialect.name != "sqlite" or not engine.url.database or engine.url.query
                or engine.url.database == ":memory:" or Path(engine.url.database).resolve() != path
                or is_default or not path.is_file()):
            raise ValueError("Source history requires the existing isolated test SQLite file.")
        self.engine = engine
        self.scope = "isolated_test"
        if activity_recorder is not None and not callable(activity_recorder):
            raise ValueError("Source Activity recorder must be callable.")
        self._activity_recorder = activity_recorder

    def start(self, record):
        self._identity(record["source"], record["id"])
        if (record.get("status") != "running" or record.get("category") not in {None, "footwear", "apparel"}
                or (record["source"] == "launch" and record.get("category") is not None)):
            raise ValueError("Use a valid source scan request.")
        try:
            started_at = datetime.fromisoformat(record["started_at"])
            if started_at.tzinfo is None or started_at.utcoffset() is None:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise ValueError("Use a timezone-aware source scan timestamp.") from None
        with self.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                count = connection.execute(select(func.count()).select_from(history_table)).scalar_one()
                if count >= MAX_RECORDS:
                    raise ValueError("Source history is full. Existing records were preserved; no scan was started.")
                connection.execute(insert(history_table).values(**{
                    key: record[key] for key in ("id", "source", "category", "status")
                }, started_at=started_at.astimezone(timezone.utc).isoformat()))
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def finish(self, record):
        self._identity(record["source"], record["id"])
        if record["status"] not in {"ready", "unavailable"}:
            raise ValueError("Only completed source outcomes may be saved.")
        result = sanitize_result(record["result"], record["source"]) if record["status"] == "ready" else None
        payload = json.dumps(result, ensure_ascii=True, separators=(",", ":")) if result is not None else None
        if payload is not None and len(payload.encode("utf-8")) > MAX_PAYLOAD_BYTES:
            raise ValueError("Source scan is too large to save safely.")
        with self.engine.begin() as connection:
            updated = connection.execute(update(history_table).where(
                history_table.c.id == record["id"], history_table.c.source == record["source"],
                history_table.c.status == "running",
            ).values(status=record["status"], result_json=payload,
                     finished_at=datetime.now(timezone.utc).isoformat()))
            if updated.rowcount != 1:
                existing = connection.execute(select(history_table).where(
                    history_table.c.id == record["id"], history_table.c.source == record["source"],
                )).mappings().first()
                if not existing or existing["status"] != record["status"] or existing["result_json"] != payload:
                    raise ValueError("This source outcome is already saved or missing.")
            if self._activity_recorder is not None:
                self._activity_recorder(connection, record, result)
        return result

    @staticmethod
    def _identity(source, job_id=None):
        if source not in SOURCES or (job_id is not None and (not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", job_id))):
            raise ValueError("Use a valid source and scan ID.")

    def _public(self, row, *, include_result=True):
        output = {key: row[key] for key in ("id", "source", "category", "status", "started_at", "finished_at")}
        output.update(scope=self.scope, durable=True, message=None)
        if row["status"] == "running":
            output.update(status="unavailable", message=INTERRUPTED_MESSAGE)
        elif row["status"] == "unavailable":
            output["message"] = FAILURE_MESSAGE
        if include_result:
            output["result"] = json.loads(row["result_json"]) if row["result_json"] else None
        return output

    def get(self, source, job_id):
        self._identity(source, job_id)
        with self.engine.connect() as connection:
            row = connection.execute(select(history_table).where(
                history_table.c.source == source, history_table.c.id == job_id,
            )).mappings().first()
        return self._public(row) if row else None

    def latest(self, source):
        self._identity(source)
        statement = select(history_table).where(
            history_table.c.source == source, history_table.c.status == "ready",
        ).order_by(history_table.c.sequence.desc()).limit(1)
        with self.engine.connect() as connection:
            row = connection.execute(statement).mappings().first()
        return self._public(row) if row else None

    def browse(self, source, *, after="", limit=20):
        self._identity(source)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
            raise ValueError("Choose 1 to 50 scans per page.")
        if after not in (None, "") and (not isinstance(after, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", after) or int(after) > 9_223_372_036_854_775_807):
            raise ValueError("Use a valid source history cursor.")
        statement = select(history_table).where(history_table.c.source == source)
        if after:
            statement = statement.where(history_table.c.sequence < int(after))
        with self.engine.connect() as connection:
            rows = connection.execute(statement.order_by(history_table.c.sequence.desc()).limit(limit + 1)).mappings().all()
        return {"jobs": [self._public(row, include_result=False) for row in rows[:limit]],
                "next_after": str(rows[limit - 1]["sequence"]) if len(rows) > limit else None,
                "scope": self.scope, "durable": True}


class PostgresSourceHistory(IsolatedSourceHistory):
    """Opt-in shared records; no implicit engine, migration or activation.

    The caller must supply a PostgreSQL engine already bound to the intended
    database. A table lock serializes the count and insert across concurrent
    requests, preserving the hard retention bound without deleting history.
    """

    def __init__(self, engine, *, scope, activity_recorder=None):
        if (scope != "shared_backend" or engine is None or engine.dialect.name != "postgresql"
                or not engine.url.database):
            raise ValueError("Shared source history requires an explicit PostgreSQL engine and scope.")
        self.engine = engine
        self.scope = "shared_backend"
        if activity_recorder is not None and not callable(activity_recorder):
            raise ValueError("Source Activity recorder must be callable.")
        self._activity_recorder = activity_recorder

    def start(self, record):
        self._identity(record["source"], record["id"])
        if (record.get("status") != "running" or record.get("category") not in {None, "footwear", "apparel"}
                or (record["source"] == "launch" and record.get("category") is not None)):
            raise ValueError("Use a valid source scan request.")
        try:
            started_at = datetime.fromisoformat(record["started_at"])
            if started_at.tzinfo is None or started_at.utcoffset() is None:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise ValueError("Use a timezone-aware source scan timestamp.") from None
        with self.engine.begin() as connection:
            connection.exec_driver_sql("LOCK TABLE source_scan_history IN SHARE ROW EXCLUSIVE MODE")
            count = connection.execute(select(func.count()).select_from(history_table)).scalar_one()
            if count >= MAX_RECORDS:
                raise ValueError("Source history is full. Existing records were preserved; no scan was started.")
            connection.execute(insert(history_table).values(**{
                key: record[key] for key in ("id", "source", "category", "status")
            }, started_at=started_at.astimezone(timezone.utc).isoformat()))
