"""Snapshot-pinned, bounded page of a FEED catalogue market check.

This module only computes a page. The caller owns durable delivery, retries,
authentication and the overall progress; it must not treat a page as a run.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from mobile_app.catalogue_bridge import _discount
from mobile_app.catalogue_prices import read_style_prices
from mobile_app.feed_scan import _price_cad
from mobile_app.feed_sync import _sanitize_pair, read_completed_feed_pair, feed_pair_id


def snapshot_rows(directory, expected_snapshot_id):
    if not isinstance(expected_snapshot_id, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_snapshot_id):
        raise ValueError("Use the displayed FEED snapshot ID.")
    directory = Path(directory)
    pair = read_completed_feed_pair(directory / "catalogue_snapshot.json", directory / "new_products.json")
    if feed_pair_id(*pair) != expected_snapshot_id:
        raise ValueError("The saved FEED snapshot has changed; reload it before checking.")
    snapshot = json.loads(_sanitize_pair(*pair)[0])
    rows = []
    for product in sorted(snapshot["products"].values(), key=lambda p: p["link"]):
        styles = product["style_codes"]
        listed_price = _price_cad(product["price"])
        # Preserve a row without a style so the run can account for it.
        for style in styles or [None]:
            rows.append({"style_code": style, "product": product["product"], "link": product["link"],
                         "listed_price": format(listed_price, "f") if listed_price is not None else None})
    return rows


def check_page(directory, *, snapshot_id, style_offset, variant_offset, variants_id,
               discount_percent, read_json, prices):
    discount = _discount(discount_percent)
    if type(style_offset) is not int or style_offset < 0 or type(variant_offset) is not int or variant_offset < 0:
        raise ValueError("Use a valid catalogue page.")
    if variants_id is not None and (not isinstance(variants_id, str) or not re.fullmatch(r"[0-9a-f]{64}", variants_id)):
        raise ValueError("Use a valid size-list identity.")
    if (variant_offset == 0) != (variants_id is None):
        raise ValueError("A continued page requires the original size-list identity.")
    rows = snapshot_rows(directory, snapshot_id)
    if style_offset >= len(rows):
        raise ValueError("Catalogue page is beyond the snapshot.")
    row = rows[style_offset]
    result = {"snapshot_id": snapshot_id, "style_offset": style_offset, "style_count": len(rows),
              "variant_offset": variant_offset, "row": row}
    if not row["style_code"]:
        result.update(status="unavailable", reason="No style code in the FEED snapshot.", variants=[],
                      variants_id=None, next_variant_offset=None, total_variants=None)
        return result
    try:
        page = read_style_prices(row["style_code"], read_json=read_json, prices=prices,
                                 listed_price=row["listed_price"], discount_percent=discount,
                                 offset=variant_offset, expected_variants_id=variants_id)
    except Exception:
        page = {"status": "unavailable", "reason": "Catalog or market data unavailable.", "variants": []}
    result.update(status=page["status"], reason=page.get("reason"), variants=page["variants"],
                  variants_id=page.get("variants_id"), next_variant_offset=page.get("next_offset"),
                  total_variants=page.get("total_variants"))
    return result
