"""Sanitized, fixed-key transport for completed home-PC FEED scrape files.

No scraper, AWS credentials, or default bucket are selected here. Callers must
inject an S3 client and explicitly configured bucket; all object keys are fixed
by this module. The latest pointer is published only after both data objects.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4


_VERSION_PREFIX = "feed/versions/"
_LATEST_KEY = "feed/latest.json"
_VERSION_RE = re.compile(r"^[a-f0-9]{32}$")
_MAX_FILE_BYTES = 2_000_000
_MAX_PRODUCTS = 20_000
_MAX_TEXT = 500


def _clean_url(value) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError:
        return None
    if (parsed.scheme != "https" or parsed.hostname != "ca.feed.store.example.test"
            or parsed.username or parsed.password or port is not None):
        return None
    path = parsed.path[:1000]
    if not path.startswith("/"):
        return None
    return urlunsplit(("https", "ca.feed.store.example.test", path, "", ""))


def _text(value, limit=_MAX_TEXT) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > limit or any(ord(ch) < 32 for ch in value):
        return None
    return value


def _product(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    link = _clean_url(value.get("link"))
    if not link:
        return None
    name = _text(value.get("product"), 300)
    codes = value.get("style_codes", [])
    if isinstance(codes, str):
        codes = codes.split(",")
    if not isinstance(codes, list):
        codes = []
    styles = [code for code in (_text(code, 100) for code in codes[:50]) if code]
    price = _text(value.get("price"), 100)
    return {"product": name, "link": link, "style_codes": styles, "price": price or ""}


def _read_json(path: str | Path) -> dict:
    raw = Path(path).read_bytes()
    if len(raw) > _MAX_FILE_BYTES:
        raise ValueError("FEED scrape file exceeds the size limit")
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("FEED scrape file must contain a JSON object")
    return value


def read_completed_feed_pair(snapshot_path: str | Path, changes_path: str | Path) -> tuple[dict, dict]:
    """Reject files from different scrapes or a pair changing during upload."""
    paths = (Path(snapshot_path), Path(changes_path))
    before = tuple((path.stat().st_size, path.stat().st_mtime_ns) for path in paths)
    snapshot, changes = (_read_json(path) for path in paths)
    after = tuple((path.stat().st_size, path.stat().st_mtime_ns) for path in paths)
    if before != after:
        raise ValueError("FEED scrape files changed while being read; retry after the scrape finishes")
    try:
        saved = [datetime.fromisoformat(data["saved_at"]) for data in (snapshot, changes)]
        if ((saved[0].tzinfo is None) != (saved[1].tzinfo is None)
                or abs(saved[0] - saved[1]) > timedelta(seconds=60)):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError("FEED snapshot and changes do not belong to the same completed scrape") from None
    return snapshot, changes


def _clean_products(value, *, previous_price=False) -> dict:
    result = {}
    entries = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    for _, item in entries:
        clean = _product(item)
        if clean:
            if previous_price and (old_price := _text(item.get("old_price"), 100)):
                clean["old_price"] = old_price
            result[clean["link"]] = clean
            if len(result) > _MAX_PRODUCTS:
                raise ValueError("FEED scrape has too many products")
    return result


def _clean_saved_at(value) -> str:
    return _text(value, 80) or ""


def _sanitize_pair(snapshot: dict, changes: dict, *, previous_prices=True) -> tuple[bytes, bytes]:
    safe_snapshot = {
        "saved_at": _clean_saved_at(snapshot.get("saved_at")),
        "products": _clean_products(snapshot.get("products")),
    }
    new_products = _clean_products(changes.get("new_products"))
    price_changes = _clean_products(changes.get("price_changes"), previous_price=previous_prices)
    safe_changes = {
        "saved_at": _clean_saved_at(changes.get("saved_at")),
        "new_products": new_products,
        "price_changes": list(price_changes.values()),
    }
    encode = lambda value: json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return encode(safe_snapshot), encode(safe_changes)


def feed_pair_id(snapshot: dict, changes: dict) -> str:
    """Identify the exact sanitized completed pair, independent of JSON key order.

    The local PC and app calculate this over the same allowlisted fields. It is
    a content identity, not proof of when the original scrape was made.
    """
    # Keep the existing identity for queued catalogue reads. The display-only
    # previous price is not an input to the current-price catalogue check.
    safe_snapshot, safe_changes = _sanitize_pair(snapshot, changes, previous_prices=False)
    canonical = json.dumps([json.loads(safe_snapshot), json.loads(safe_changes)],
                           ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def publish_feed_snapshot(snapshot_path: str | Path, changes_path: str | Path, *, s3_client, bucket: str) -> str:
    """Sanitize and publish the supplied pair; return its opaque version ID.

    The caller owns AWS authentication and must restrict it to ``feed/*``.
    This function emits no logs and never accepts a caller-controlled key.
    """
    snapshot_bytes, changes_bytes = _sanitize_pair(*read_completed_feed_pair(snapshot_path, changes_path))
    version = uuid4().hex
    base = f"{_VERSION_PREFIX}{version}/"
    s3_client.put_object(Bucket=bucket, Key=base + "catalogue_snapshot.json", Body=snapshot_bytes,
                         ContentType="application/json", ServerSideEncryption="AES256")
    s3_client.put_object(Bucket=bucket, Key=base + "new_products.json", Body=changes_bytes,
                         ContentType="application/json", ServerSideEncryption="AES256")
    pointer = json.dumps({"version": version, "published_at": datetime.now(timezone.utc).isoformat()},
                         separators=(",", ":")).encode("utf-8")
    s3_client.put_object(Bucket=bucket, Key=_LATEST_KEY, Body=pointer,
                         ContentType="application/json", ServerSideEncryption="AES256")
    return version


def _body_bytes(response) -> bytes:
    body = response.get("Body")
    if hasattr(body, "read"):
        try:
            return body.read(_MAX_FILE_BYTES + 1)
        finally:
            if hasattr(body, "close"):
                body.close()
    return bytes(body or b"")


def _read_feed_snapshot(s3_client, *, bucket: str) -> tuple[tuple[dict, dict], str] | None:
    """Read the latest complete pair and its validated UTC publication time."""
    try:
        pointer_response = s3_client.get_object(Bucket=bucket, Key=_LATEST_KEY)
    except Exception as exc:
        if getattr(exc, "response", {}).get("Error", {}).get("Code") in {"NoSuchKey", "404", "NotFound"}:
            return None
        raise
    pointer_bytes = _body_bytes(pointer_response)
    if len(pointer_bytes) > _MAX_FILE_BYTES:
        raise ValueError("FEED snapshot pointer exceeds the size limit")
    pointer = json.loads(pointer_bytes.decode("utf-8"))
    version = pointer.get("version") if isinstance(pointer, dict) else None
    if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
        raise ValueError("FEED snapshot pointer is invalid")
    published_at = pointer.get("published_at")
    try:
        timestamp = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError
        timestamp = timestamp.astimezone(timezone.utc)
    except (AttributeError, TypeError, ValueError):
        raise ValueError("FEED snapshot publication time is invalid") from None
    base = f"{_VERSION_PREFIX}{version}/"

    def read(key):
        raw = _body_bytes(s3_client.get_object(Bucket=bucket, Key=base + key))
        if len(raw) > _MAX_FILE_BYTES:
            raise ValueError("FEED snapshot object exceeds the size limit")
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("FEED snapshot object is invalid")
        return parsed

    snapshot = read("catalogue_snapshot.json")
    changes = read("new_products.json")
    # Re-apply the same allowlist when reading stored objects.
    clean_snapshot, clean_changes = _sanitize_pair(snapshot, changes)
    return (json.loads(clean_snapshot), json.loads(clean_changes)), timestamp.isoformat().replace("+00:00", "Z")


def load_feed_snapshot(s3_client, *, bucket: str) -> tuple[dict, dict] | None:
    """Read the latest complete pair; returns None when no pointer exists."""
    latest = _read_feed_snapshot(s3_client, bucket=bucket)
    return latest[0] if latest is not None else None


def load_feed_scan_from_s3(s3_client, *, bucket: str) -> dict | None:
    """Return app-ready items with UTC publication age metadata, or None."""
    latest = _read_feed_snapshot(s3_client, bucket=bucket)
    if latest is None:
        return None
    pair, published_at = latest
    from mobile_app.feed_scan import present_feed_results

    published = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
    stale = datetime.now(timezone.utc) - published > timedelta(days=7)
    return {"items": present_feed_results(*pair), "published_at": published_at, "stale": stale,
            "snapshot_id": feed_pair_id(*pair)}


def load_local_feed_scan(snapshot_path: str | Path, changes_path: str | Path) -> list[dict]:
    """Show the same validated, sanitized completed pair in the local preview."""
    return load_local_feed_scan_with_id(snapshot_path, changes_path)[0]


def load_local_feed_scan_with_id(snapshot_path: str | Path, changes_path: str | Path) -> tuple[list[dict], str]:
    pair = read_completed_feed_pair(snapshot_path, changes_path)
    safe_snapshot, safe_changes = _sanitize_pair(*pair)
    from mobile_app.feed_scan import present_feed_results

    return present_feed_results(json.loads(safe_snapshot), json.loads(safe_changes)), feed_pair_id(*pair)
