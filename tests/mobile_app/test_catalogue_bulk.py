import json

import pytest

from mobile_app.catalogue_bulk import check_page, snapshot_rows
from mobile_app.feed_sync import read_completed_feed_pair, feed_pair_id


def pair(tmp_path):
    snapshot = {"saved_at": "2026-11-01T12:00:00", "products": {
        "x": {"product": "Shoe", "link": "https://ca.feed.store.example.test/shoe",
              "style_codes": ["AB123-100"], "price": "$100.00"},
        "y": {"product": "Other", "link": "https://ca.feed.store.example.test/other", "price": "N/A"}}}
    changes = {"saved_at": "2026-11-01T12:00:00", "new_products": {}, "price_changes": []}
    (tmp_path / "catalogue_snapshot.json").write_text(json.dumps(snapshot), encoding="utf-8")
    (tmp_path / "new_products.json").write_text(json.dumps(changes), encoding="utf-8")
    return feed_pair_id(snapshot, changes)


def test_snapshot_change_is_rejected_and_missing_style_is_counted(tmp_path):
    identity = pair(tmp_path)
    rows = snapshot_rows(tmp_path, identity)
    assert len(rows) == 2 and rows[0]["style_code"] is None
    result = check_page(tmp_path, snapshot_id=identity, style_offset=0, variant_offset=0,
                        variants_id=None, discount_percent="0", read_json=None, prices=None)
    assert result["status"] == "unavailable" and result["style_count"] == 2
    snapshot = tmp_path / "catalogue_snapshot.json"
    data = json.loads(snapshot.read_text(encoding="utf-8"))
    data["products"]["x"]["price"] = "$101"
    snapshot.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="changed"):
        snapshot_rows(tmp_path, identity)


def test_continuation_requires_original_size_list_id(tmp_path):
    identity = pair(tmp_path)
    with pytest.raises(ValueError, match="size-list identity"):
        check_page(tmp_path, snapshot_id=identity, style_offset=1, variant_offset=4, variants_id=None,
                   discount_percent="0", read_json=None, prices=None)
