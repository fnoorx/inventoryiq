"""Read-only presenter for completed The FEED catalogue scraper results.

This module does not start the home-PC Selenium/Okta worker. It only adapts
the worker's already saved JSON files for the phone app.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


_FOOTWEAR = re.compile(r"\b(shoes?|cleats?|slides?|spikes?|sandals?|boots?|slippers?|sneakers?|trainers?|runners?)\b", re.I)
_APPAREL = re.compile(
    r"\b(apparel|bottoms?|bralettes?|bras?|corsets?|crew|dresses?|fleece|hoodies?|jackets?|"
    r"jerseys?|joggers?|jumpsuits?|leggings?|mid layer|pants?|parkas?|polos?|puffers?|shirts?|shorts?|"
    r"singlets?|skirts?|socks?|sweaters?|sweatpants?|sweatshirts?|tanks?|tees?|thermal|tights?|tght|"
    r"tops?|tracksuits?|vests?)\b",
    re.I,
)
_KIDS = re.compile(r"\b(bab(?:y|ies)|boys?|girls?|infants?|kids?|preschool|toddlers?|youth)\b", re.I)
_WOMENS = re.compile(r"\b(woman|women|womens|wmns)\b|^W(?:\s|MNS\b)", re.I)


def _category(name: str | None) -> str | None:
    if not name:
        return None
    if _FOOTWEAR.search(name):
        return "footwear"
    if _APPAREL.search(name):
        return "apparel"
    return "other"


def _audience(name: str | None) -> str:
    name = str(name or "").strip()
    if _KIDS.search(name):
        return "kids"
    if _WOMENS.search(name):
        return "womens"
    return "mens"


def _price_cad(value: Any) -> Decimal | None:
    """Parse the worker's displayed CAD price without inventing a missing value."""
    if value is None:
        return None
    text = str(value).strip().upper().replace("CAD", "").replace("$", "").replace(",", "").strip()
    if not text:
        return None
    try:
        amount = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def _style_codes(value: Any) -> list[str]:
    if isinstance(value, str):
        values = value.split(",")
    elif isinstance(value, list):
        values = value
    else:
        return []
    return [str(code).strip() for code in values if str(code).strip()]


def _present(product: dict[str, Any], *, change_type: str) -> dict[str, Any]:
    name = product.get("product")
    link = product.get("link")
    row = {
        "source": "the_feed",
        "name": str(name).strip() if name else None,
        "style_codes": _style_codes(product.get("style_codes")),
        "listed_price_cad": _price_cad(product.get("price")),
        "url": str(link).strip() if link else None,
        "image_url": None,
        "category": _category(str(name)) if name else None,
        "audience": _audience(name),
        "change_type": change_type,
    }
    if change_type == "price_change":
        row["previous_price_cad"] = _price_cad(product.get("old_price"))
    return row


def present_feed_results(snapshot: Any, changes: Any) -> list[dict[str, Any]]:
    """Adapt saved snapshot and change payloads to the shared scan item shape.

    New product alerts are surfaced first, followed by price changes and then
    unchanged products from the latest full snapshot. Products are identified
    by normalized URL, matching the existing scraper's snapshot key.
    """
    snapshot_products = snapshot.get("products", {}) if isinstance(snapshot, dict) else {}
    change_payload = changes if isinstance(changes, dict) else {}
    new_products = change_payload.get("new_products", {})
    price_changes = change_payload.get("price_changes", [])

    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(product: Any, change_type: str) -> None:
        if not isinstance(product, dict):
            return
        item = _present(product, change_type=change_type)
        key = (item["url"] or "").lower().removesuffix(".html")
        if key and key in seen:
            return
        if key:
            seen.add(key)
        items.append(item)

    if isinstance(new_products, dict):
        for product in new_products.values():
            add(product, "new")
    elif isinstance(new_products, list):
        for product in new_products:
            add(product, "new")

    if isinstance(price_changes, list):
        for product in price_changes:
            add(product, "price_change")

    if isinstance(snapshot_products, dict):
        for product in snapshot_products.values():
            add(product, "current")
    elif isinstance(snapshot_products, list):
        for product in snapshot_products:
            add(product, "current")
    return items


def load_feed_scan_results(
    snapshot_path: str | Path,
    changes_path: str | Path,
) -> list[dict[str, Any]]:
    """Read existing completed result files without triggering any scraper work."""
    def read(path: str | Path) -> Any:
        try:
            with Path(path).open("r", encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, json.JSONDecodeError):
            return {}

    return present_feed_results(read(snapshot_path), read(changes_path))
