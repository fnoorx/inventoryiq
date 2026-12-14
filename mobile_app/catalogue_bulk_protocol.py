"""Bounded page messages and crash-safe local journal for FEED bulk checks."""
from __future__ import annotations

from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import re

from mobile_app.catalogue_bridge import _date, _discount, _now, _uuid, encode


def request_message(parent_id, snapshot_id, step, style_offset, variant_offset, variants_id,
                    discount_percent, *, now=None):
    now = _now(now)
    if not isinstance(snapshot_id, str) or not re.fullmatch(r"[0-9a-f]{64}", snapshot_id):
        raise ValueError("Invalid snapshot ID.")
    if any(type(n) is not int or not 0 <= n <= 2_000_000 for n in (step, style_offset, variant_offset)):
        raise ValueError("Invalid page cursor.")
    if (variant_offset == 0 and variants_id is not None or variant_offset != 0 and
            (not isinstance(variants_id, str) or not re.fullmatch(r"[0-9a-f]{64}", variants_id))):
        raise ValueError("Invalid size-list identity.")
    return {"version": 2, "parent_id": _uuid(parent_id), "snapshot_id": snapshot_id,
            "step": step, "style_offset": style_offset, "variant_offset": variant_offset,
            "variants_id": variants_id, "discount_percent": _discount(discount_percent),
            "created_at": now.isoformat(), "expires_at": (now + timedelta(seconds=600)).isoformat()}


def parse_request(body, *, now=None, allow_expired=False):
    now = _now(now)
    if isinstance(body, str):
        if len(body.encode("utf-8")) > 4096:
            raise ValueError("Oversized page request.")
        body = json.loads(body)
    fields = {"version", "parent_id", "snapshot_id", "step", "style_offset", "variant_offset",
              "variants_id", "discount_percent", "created_at", "expires_at"}
    if not isinstance(body, dict) or set(body) != fields or body["version"] != 2:
        raise ValueError("Invalid page request.")
    created, expires = _date(body["created_at"]), _date(body["expires_at"])
    expected = request_message(body["parent_id"], body["snapshot_id"], body["step"],
                               body["style_offset"], body["variant_offset"], body["variants_id"],
                               body["discount_percent"], now=created)
    if body != expected or created > now + timedelta(seconds=5) or (not allow_expired and expires <= now):
        raise ValueError("Invalid or expired page request.")
    encode(body)
    return body


def result_message(request, page=None, *, error=None, now=None):
    now = _now(now)
    request = parse_request(request, now=now, allow_expired=True)
    if (page is None) == (error is None) or error not in (None, "unavailable", "snapshot_changed", "uncertain"):
        raise ValueError("Invalid page outcome.")
    result = {"version": 2, "request": request, "page": page, "error": error, "finished_at": now.isoformat()}
    encode(result)
    return result


def parse_result(body, *, expected_request, now=None):
    now = _now(now)
    if isinstance(body, str):
        if len(body.encode("utf-8")) > 4096:
            raise ValueError("Oversized page result.")
        body = json.loads(body)
    if not isinstance(body, dict) or set(body) != {"version", "request", "page", "error", "finished_at"}:
        raise ValueError("Invalid page result.")
    if body["version"] != 2 or body["request"] != expected_request:
        raise ValueError("Page result does not match the saved request.")
    parse_request(expected_request, now=now, allow_expired=True)
    finished = _date(body["finished_at"])
    if finished < _date(expected_request["created_at"]) - timedelta(seconds=5) or finished > now + timedelta(seconds=5):
        raise ValueError("Invalid result time.")
    page, error = body["page"], body["error"]
    if (page is None) == (error is None) or error not in (None, "unavailable", "snapshot_changed", "uncertain"):
        raise ValueError("Invalid page outcome.")
    if page is not None:
        fields = {"snapshot_id", "style_offset", "style_count", "variant_offset", "row", "status", "reason",
                  "variants", "variants_id", "next_variant_offset", "total_variants"}
        if not isinstance(page, dict) or set(page) != fields:
            raise ValueError("Invalid page fields.")
        if any(page[key] != expected_request[key] for key in ("snapshot_id", "style_offset", "variant_offset")):
            raise ValueError("Invalid page identity.")
        if (type(page["style_count"]) is not int or not page["style_offset"] < page["style_count"] <= 1_000_000
                or page["status"] not in {"complete", "partial", "unavailable"}
                or not isinstance(page["row"], dict) or not isinstance(page["variants"], list)
                or len(page["variants"]) > 4):
            raise ValueError("Invalid page contents.")
        nxt = page["next_variant_offset"]
        if nxt is not None and (type(nxt) is not int or nxt != page["variant_offset"] + len(page["variants"])
                                or not page["variants"] or nxt > 100):
            raise ValueError("Invalid continuation.")
        if nxt is not None and (not isinstance(page["variants_id"], str)
                                or not re.fullmatch(r"[0-9a-f]{64}", page["variants_id"])):
            raise ValueError("Invalid size-list identity.")
        row = page["row"]
        if set(row) != {"style_code", "product", "link", "listed_price"}:
            raise ValueError("Invalid FEED row.")
        if any(value is not None and (not isinstance(value, str) or len(value) > 1000)
               for value in row.values()):
            raise ValueError("Invalid FEED row values.")
        if row["listed_price"] is not None and not re.fullmatch(r"\d{1,8}(?:\.\d{1,2})?", row["listed_price"]):
            raise ValueError("Invalid FEED listed price.")
        from mobile_app.feed_sync import _clean_url
        if row["link"] is not None and _clean_url(row["link"]) != row["link"]:
            raise ValueError("Invalid FEED link.")
        if page["reason"] is not None and (not isinstance(page["reason"], str) or len(page["reason"]) > 120):
            raise ValueError("Invalid result reason.")
        if not page["variants"] and (page["status"] != "unavailable" or nxt is not None or page["total_variants"] is not None):
            raise ValueError("Invalid unavailable page.")
        if page["variants"]:
            total = page["total_variants"]
            if (type(total) is not int or not 1 <= total <= 100
                    or page["variant_offset"] + len(page["variants"]) > total
                    or (nxt is None) != (page["variant_offset"] + len(page["variants"]) == total)
                    or (expected_request["variants_id"] is not None
                        and page["variants_id"] != expected_request["variants_id"])):
                raise ValueError("Invalid size coverage.")
            from mobile_app.catalogue_prices import estimate_from_ask
            for item in page["variants"]:
                names = {"size", "lowest_ask", "highest_bid", "flex_lowest_ask", "beat_us", "status",
                         "discounted_list_price", "estimated_payout", "estimated_profit", "assumption"}
                if (not isinstance(item, dict) or set(item) != names or not isinstance(item["size"], str)
                        or not 1 <= len(item["size"]) <= 240 or item["status"] not in {"available", "unavailable"}):
                    raise ValueError("Invalid size result.")
                for key in ("lowest_ask", "highest_bid", "flex_lowest_ask", "beat_us"):
                    amount = item[key]
                    if amount is not None and (not isinstance(amount, str) or not re.fullmatch(r"\d{1,8}(?:\.\d{1,2})?", amount)):
                        raise ValueError("Invalid market price.")
                expected = estimate_from_ask(item["lowest_ask"], row["listed_price"], expected_request["discount_percent"])
                if any(item[key] != value for key, value in expected.items()):
                    raise ValueError("Invalid estimated proceeds.")
    encode(body)
    return body


class BulkPageJournal:
    """Exclusive per-page claim and immutable result; interrupted reads fail closed."""
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _create(path, body):
        try:
            with path.open("x", encoding="utf-8") as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            return True
        except FileExistsError:
            return False

    def claim(self, request, *, now):
        request = parse_request(request, now=now)
        key = hashlib.sha256(f"{request['parent_id']}:{request['step']}".encode()).hexdigest()
        path = self.directory / (key + ".request.json")
        result_path = self.directory / (key + ".result.json")
        body = encode(request)
        if self._create(path, body):
            return None
        if path.read_text(encoding="utf-8") != body:
            raise ValueError("Page ID was reused for another request.")
        if not result_path.exists():
            return self.finish(request, result_message(request, error="uncertain", now=now), now=now)
        result = result_path.read_text(encoding="utf-8")
        parse_result(result, expected_request=request, now=now)
        return result

    def finish(self, request, result, *, now):
        key = hashlib.sha256(f"{request['parent_id']}:{request['step']}".encode()).hexdigest()
        path = self.directory / (key + ".result.json")
        body = encode(result)
        parse_result(body, expected_request=request, now=now)
        self._create(path, body)
        saved = path.read_text(encoding="utf-8")
        if saved != body:
            raise ValueError("Conflicting page results.")
        return saved
