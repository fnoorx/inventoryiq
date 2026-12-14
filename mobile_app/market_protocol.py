"""Versioned, bounded messages for the optional local Seller View worker."""

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from uuid import uuid4

from mobile_app.market import StockxSellerMarket, timestamp
from mobile_app.stockx_browser import product_page_url
from services.stockx_market_history import MarketHistoryError, _identifier


VERSION = 1
MAX_BODY_BYTES = 200_000
REQUEST_TTL_SECONDS = 25


def _now(now):
    value = now if now is not None else datetime.now(timezone.utc)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise MarketHistoryError("Market worker messages require aware timestamps.")
    return value


def encode_message(value):
    try:
        body = json.dumps(value, allow_nan=False, separators=(",", ":"))
        if len(body.encode("utf-8")) > MAX_BODY_BYTES:
            raise ValueError
        return body
    except (ValueError, TypeError):
        raise MarketHistoryError("The market worker message is invalid or oversized.") from None


def _body(body, fields):
    try:
        if isinstance(body, str):
            if len(body.encode("utf-8")) > MAX_BODY_BYTES:
                raise ValueError
            body = json.loads(body, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        encode_message(body)
        if not isinstance(body, dict) or set(body) != set(fields) or type(body["version"]) is not int or body["version"] != VERSION:
            raise ValueError
        return body
    except (ValueError, TypeError, KeyError):
        raise MarketHistoryError("The market worker message has an unsupported schema.") from None


def request_message(product, scope, request_id=None, now=None, ttl_seconds=REQUEST_TTL_SECONDS):
    now = _now(now)
    if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= REQUEST_TTL_SECONDS:
        raise MarketHistoryError("The market worker deadline is invalid.")
    if not isinstance(product, dict):
        raise MarketHistoryError("The market worker requires a catalog product.")
    message = {"version": VERSION, "request_id": str(uuid4()) if request_id is None else request_id,
               "created_at": now.isoformat(), "expires_at": (now + timedelta(seconds=ttl_seconds)).isoformat(),
               "product": {"product_id": product.get("product_id"),
                           "variant_id": product.get("variant_id") if scope == "size" else None,
                           "variant_value": product.get("variant_value") if scope == "size" else None,
                           "stockx_url": product.get("stockx_url")}, "scope": scope}
    return parse_request(message, now=now)


def parse_request(body, now=None):
    now = _now(now)
    body = _body(body, ("version", "request_id", "created_at", "expires_at", "product", "scope"))
    try:
        if body["request_id"] != _identifier(body["request_id"]) or body["scope"] not in {"product", "size"}:
            raise ValueError
        created, expires = timestamp(body["created_at"]), timestamp(body["expires_at"])
        if not created < expires <= created + timedelta(seconds=REQUEST_TTL_SECONDS) or not created <= now + timedelta(seconds=5) or expires <= now:
            raise ValueError
        product = body["product"]
        if not isinstance(product, dict) or set(product) != {"product_id", "variant_id", "variant_value", "stockx_url"}:
            raise ValueError
        if product["product_id"] != _identifier(product["product_id"]):
            raise ValueError
        product_page_url(product["stockx_url"])
        if body["scope"] == "size":
            if product["variant_id"] != _identifier(product["variant_id"]) or not isinstance(product["variant_value"], str) or not product["variant_value"].strip() or len(product["variant_value"]) > 80:
                raise ValueError
        elif product["variant_id"] is not None or product["variant_value"] is not None:
            raise ValueError
        return body
    except (ValueError, TypeError, KeyError):
        raise MarketHistoryError("The market worker request identity or deadline is invalid.") from None


def validate_raw(request, raw, now=None):
    now = _now(now)
    try:
        if not isinstance(raw, dict) or set(raw) != {"product_id", "viewer_context", "currency", "market", "image_url", "replies", "fetched_at"}:
            raise ValueError
        fetched = timestamp(raw["fetched_at"])
        if not timestamp(request["created_at"]) - timedelta(seconds=5) <= fetched <= now + timedelta(seconds=5) or fetched > timestamp(request["expires_at"]):
            raise ValueError
        if not isinstance(raw["replies"], list) or any(not isinstance(reply, dict) or set(reply) != {"operation", "variables", "status", "text"} for reply in raw["replies"]):
            raise ValueError
        report = StockxSellerMarket(SimpleNamespace(read=lambda *_: raw)).lookup(request["product"], request["scope"])
        if report["status"] != "partial":
            raise ValueError
        return report
    except (ValueError, TypeError, KeyError, AttributeError):
        raise MarketHistoryError("The worker did not return verified Seller View sales for this request.") from None


def result_message(request, raw=None, now=None):
    now = _now(now)
    request = parse_request(request, now=now)
    if raw is not None:
        validate_raw(request, raw, now=now)
    return {"version": VERSION, "request_id": request["request_id"],
            "product_id": request["product"]["product_id"], "variant_id": request["product"]["variant_id"],
            "scope": request["scope"], "status": "ok" if raw is not None else "unavailable",
            "fetched_at": raw["fetched_at"] if raw is not None else now.isoformat(), "raw": raw}


def parse_result(body, expected_request=None, now=None):
    now = _now(now)
    body = _body(body, ("version", "request_id", "product_id", "variant_id", "scope", "status", "fetched_at", "raw"))
    try:
        if body["request_id"] != _identifier(body["request_id"]) or body["product_id"] != _identifier(body["product_id"]) or body["scope"] not in {"size", "product"}:
            raise ValueError
        if body["scope"] == "size":
            if body["variant_id"] != _identifier(body["variant_id"]):
                raise ValueError
        elif body["variant_id"] is not None:
            raise ValueError
        fetched = timestamp(body["fetched_at"])
        if fetched > now + timedelta(seconds=5) or now - fetched > timedelta(seconds=REQUEST_TTL_SECONDS):
            raise ValueError
        if body["status"] not in {"ok", "unavailable"} or (body["raw"] is None) != (body["status"] == "unavailable"):
            raise ValueError
        if expected_request is not None:
            request = parse_request(expected_request, now=now)
            if any(body[name] != request[name] for name in ("request_id", "scope")) or any(body[name] != request["product"][name] for name in ("product_id", "variant_id")):
                raise ValueError
            if not timestamp(request["created_at"]) - timedelta(seconds=5) <= fetched <= timestamp(request["expires_at"]):
                raise ValueError
            if body["raw"] is not None:
                if body["raw"].get("fetched_at") != body["fetched_at"]:
                    raise ValueError
                validate_raw(request, body["raw"], now=now)
        elif body["raw"] is not None:
            raise ValueError  # Never accept raw sales without their request context.
        return body
    except (ValueError, TypeError, KeyError, AttributeError):
        raise MarketHistoryError("The market worker response identity or deadline is invalid.") from None
