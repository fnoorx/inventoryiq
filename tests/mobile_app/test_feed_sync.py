import io
import json
from decimal import Decimal
from datetime import datetime, timedelta, timezone

import pytest

from mobile_app.feed_sync import (load_feed_scan_from_s3, load_feed_snapshot, publish_feed_snapshot,
                                 read_completed_feed_pair, feed_pair_id)


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.puts = []

    def put_object(self, **kwargs):
        self.puts.append(kwargs["Key"])
        self.objects[kwargs["Key"]] = kwargs["Body"]

    def get_object(self, *, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key])}


def _files(tmp_path):
    snapshot = tmp_path / "catalogue_snapshot.json"
    changes = tmp_path / "new_products.json"
    snapshot.write_text(json.dumps({
        "saved_at": "2026-11-02T20:00:00",
        "products": {
            "unsafe-key": {
                "product": "Shoe",
                "link": "https://ca.feed.store.example.test/shoe.html?session=secret#fragment",
                "style_codes": ["AB1234-100"], "price": "$129.99",
                "extra": "must not be published",
            },
            "bad": {"product": "Bad", "link": "https://evil.example/item", "price": "1"},
        },
    }), encoding="utf-8")
    changes.write_text(json.dumps({
        "saved_at": "2026-11-02T20:00:01",
        "new_products": {"x": {"product": "Hat", "link": "https://ca.feed.store.example.test/hat", "price": "N/A"}},
        "price_changes": [{"product": "Shoe", "link": "https://ca.feed.store.example.test/shoe.html",
                           "price": "$119", "old_price": "$129.99"}],
    }), encoding="utf-8")
    return snapshot, changes


def test_publish_then_read_sanitized_pair_using_only_fixed_keys(tmp_path):
    snapshot_path, changes_path = _files(tmp_path)
    s3 = FakeS3()

    version = publish_feed_snapshot(snapshot_path, changes_path, s3_client=s3, bucket="bucket")
    snapshot, changes = load_feed_snapshot(s3, bucket="bucket")
    app_data = load_feed_scan_from_s3(s3, bucket="bucket")

    assert len(version) == 32
    assert s3.puts == [
        f"feed/versions/{version}/catalogue_snapshot.json",
        f"feed/versions/{version}/new_products.json",
        "feed/latest.json",
    ]
    item = next(iter(snapshot["products"].values()))
    assert item == {"product": "Shoe", "link": "https://ca.feed.store.example.test/shoe.html",
                    "style_codes": ["AB1234-100"], "price": "$129.99"}
    assert len(snapshot["products"]) == 1
    assert len(changes["new_products"]) == 1
    assert changes["price_changes"][0]["price"] == "$119"
    assert app_data["stale"] is False
    assert app_data["published_at"].endswith("Z")
    assert app_data["snapshot_id"] == feed_pair_id(*read_completed_feed_pair(snapshot_path, changes_path))
    assert app_data["items"][0]["source"] == "the_feed"
    assert any(item["listed_price_cad"] == Decimal("119") for item in app_data["items"])
    [price_change] = [item for item in app_data["items"] if item["change_type"] == "price_change"]
    assert price_change["previous_price_cad"] == Decimal("129.99")
    assert b"session" not in s3.objects[f"feed/versions/{version}/catalogue_snapshot.json"]
    assert b"extra" not in s3.objects[f"feed/versions/{version}/catalogue_snapshot.json"]


def test_snapshot_identity_changes_with_sanitized_content_but_not_key_order(tmp_path):
    paths = _files(tmp_path)
    snapshot, changes = read_completed_feed_pair(*paths)
    identity = feed_pair_id(snapshot, changes)
    assert identity == feed_pair_id(dict(reversed(list(snapshot.items()))), changes)
    changes["price_changes"][0].pop("old_price")
    assert identity == feed_pair_id(snapshot, changes)
    snapshot["products"]["unsafe-key"]["price"] = "$130.00"
    assert identity != feed_pair_id(snapshot, changes)


def test_snapshot_age_uses_utc_publication_time_and_flags_after_seven_days(tmp_path):
    snapshot_path, changes_path = _files(tmp_path)
    s3 = FakeS3()
    version = publish_feed_snapshot(snapshot_path, changes_path, s3_client=s3, bucket="bucket")
    stale_time = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    s3.objects["feed/latest.json"] = json.dumps({"version": version, "published_at": stale_time}).encode()

    data = load_feed_scan_from_s3(s3, bucket="bucket")

    assert data["stale"] is True
    assert data["published_at"] == stale_time.replace("+00:00", "Z")
    assert data["items"]


def test_pointer_published_only_after_both_versioned_objects(tmp_path):
    class FailingS3(FakeS3):
        def put_object(self, **kwargs):
            if kwargs["Key"].endswith("new_products.json"):
                raise RuntimeError("upload failure")
            super().put_object(**kwargs)

    snapshot_path, changes_path = _files(tmp_path)
    s3 = FailingS3()
    with pytest.raises(RuntimeError):
        publish_feed_snapshot(snapshot_path, changes_path, s3_client=s3, bucket="bucket")
    assert "feed/latest.json" not in s3.objects


def test_loader_rejects_non_version_pointer_and_has_no_caller_controlled_keys():
    s3 = FakeS3()
    s3.objects["feed/latest.json"] = b'{"version":"../../other","published_at":"2026-11-02T00:00:00Z"}'
    with pytest.raises(ValueError, match="pointer is invalid"):
        load_feed_snapshot(s3, bucket="bucket")
    assert s3.puts == []


def test_publish_rejects_snapshot_and_changes_from_different_scrapes(tmp_path):
    snapshot_path, changes_path = _files(tmp_path)
    changes = json.loads(changes_path.read_text(encoding="utf-8"))
    changes["saved_at"] = "2026-11-03T20:00:00"
    changes_path.write_text(json.dumps(changes), encoding="utf-8")
    s3 = FakeS3()
    with pytest.raises(ValueError, match="same completed scrape"):
        publish_feed_snapshot(snapshot_path, changes_path, s3_client=s3, bucket="bucket")
    assert s3.puts == []
