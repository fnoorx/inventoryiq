import json
from decimal import Decimal

from mobile_app.feed_scan import load_feed_scan_results, present_feed_results


def test_present_feed_results_adapts_saved_snapshot_and_changes():
    snapshot = {
        "products": {
            "https://ca.feed.store.example.test/shoe.html": {
                "product": "Sample Runner Shoe",
                "link": "https://ca.feed.store.example.test/shoe.html",
                "style_codes": ["AB1234-100"],
                "price": "$129.99",
            },
            "https://ca.feed.store.example.test/top": {
                "product": "Sample Cotton Hoodie",
                "link": "https://ca.feed.store.example.test/top",
                "style_codes": [],
                "price": "N/A",
            },
        }
    }
    changes = {
        "new_products": {
            "https://ca.feed.store.example.test/shoe.html": snapshot["products"]["https://ca.feed.store.example.test/shoe.html"]
        },
        "price_changes": [
            {
                "product": "Sample Cotton Hoodie",
                "link": "https://ca.feed.store.example.test/top",
                "style_codes": [],
                "price": "CAD 85.00",
                "old_price": "79.00",
            }
        ],
    }

    items = present_feed_results(snapshot, changes)

    assert [item["change_type"] for item in items] == ["new", "price_change"]
    assert items[0] == {
        "source": "the_feed",
        "name": "Sample Runner Shoe",
        "style_codes": ["AB1234-100"],
        "listed_price_cad": Decimal("129.99"),
        "url": "https://ca.feed.store.example.test/shoe.html",
        "image_url": None,
        "category": "footwear",
        "audience": "mens",
        "change_type": "new",
    }
    assert items[1]["listed_price_cad"] == Decimal("85.00")
    assert items[1]["category"] == "apparel"


def test_present_feed_results_keeps_unknown_price_nullable_and_invalid_payloads_safe():
    items = present_feed_results(
        {"products": {"x": {"product": "Mystery item", "link": "x", "price": "N/A"}}},
        {"new_products": [], "price_changes": "not-a-list"},
    )

    assert len(items) == 1
    assert items[0]["listed_price_cad"] is None
    assert items[0]["category"] == "other"
    assert items[0]["change_type"] == "current"


def test_load_feed_scan_results_reads_existing_files_without_requiring_both(tmp_path):
    snapshot_path = tmp_path / "catalogue_snapshot.json"
    changes_path = tmp_path / "new_products.json"
    snapshot_path.write_text(json.dumps({"products": {}}), encoding="utf-8")
    changes_path.write_text(
        json.dumps({"new_products": {"x": {"product": "Cap", "link": "x", "price": ""}}}),
        encoding="utf-8",
    )

    items = load_feed_scan_results(snapshot_path, changes_path)

    assert items[0]["source"] == "the_feed"
    assert items[0]["listed_price_cad"] is None
    assert items[0]["url"] == "x"
