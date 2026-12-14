import json

import pytest

from scripts.run_feed_local import run


def _pair(directory):
    (directory / "catalogue_snapshot.json").write_text(json.dumps({
        "saved_at": "2026-11-04T10:00:00",
        "products": {"shoe": {"product": "Shoe", "link": "https://ca.feed.store.example.test/shoe", "price": "$20"}},
    }), encoding="utf-8")
    (directory / "new_products.json").write_text(json.dumps({
        "saved_at": "2026-11-04T10:00:01", "new_products": {}, "price_changes": [],
    }), encoding="utf-8")


def test_default_local_run_only_validates_completed_pair(tmp_path):
    _pair(tmp_path)
    before = ((tmp_path / "catalogue_snapshot.json").read_bytes(),
              (tmp_path / "new_products.json").read_bytes())
    assert run(tmp_path)["products"] == 1
    assert ((tmp_path / "catalogue_snapshot.json").read_bytes(),
            (tmp_path / "new_products.json").read_bytes()) == before


def test_scrape_requires_credentials_file_before_chrome(tmp_path):
    with pytest.raises(ValueError, match="credentials file is missing"):
        run(tmp_path, scrape=True)


def test_scrape_uses_selected_directory_and_env_file(monkeypatch, tmp_path):
    from services import scrape_catalogue

    _pair(tmp_path)
    env_file = tmp_path / "synthetic.env"
    env_file.write_text("CATALOG_USERNAME=synthetic\nCATALOG_PASSWORD=synthetic\n", encoding="utf-8")
    calls = []
    monkeypatch.setattr(scrape_catalogue, "main", lambda **kwargs: calls.append(kwargs))

    assert run(tmp_path, scrape=True, env_file=env_file)["products"] == 1
    assert calls == [{"snapshot_path": tmp_path / "catalogue_snapshot.json",
                      "new_products_path": tmp_path / "new_products.json"}]


def test_scrape_forwards_an_optional_progress_callback(monkeypatch, tmp_path):
    from services import scrape_catalogue

    _pair(tmp_path)
    env_file = tmp_path / "synthetic.env"
    env_file.write_text("CATALOG_USERNAME=synthetic\nCATALOG_PASSWORD=synthetic\n", encoding="utf-8")
    calls = []
    monkeypatch.setattr(scrape_catalogue, "main", lambda **kwargs: calls.append(kwargs))
    callback = lambda pages, products: None

    run(tmp_path, scrape=True, env_file=env_file, progress=callback)
    assert calls[0]["progress"] is callback


def test_local_upload_waits_for_a_fresh_complete_scan(monkeypatch, tmp_path):
    from services import scrape_catalogue

    env_file = tmp_path / "synthetic.env"
    env_file.write_text("CATALOG_USERNAME=synthetic\nCATALOG_PASSWORD=synthetic\n", encoding="utf-8")
    options = {"publish_bucket": "bucket", "uploader_profile": "feed-uploader"}
    calls = []

    def fake_publish(directory, *, bucket, profile):
        calls.append((directory, bucket, profile))
        return "saved-version"

    monkeypatch.setattr("scripts.run_feed_local.publish", fake_publish)
    def incomplete_scrape(**kwargs):
        raise RuntimeError("Scrape interrupted")

    _pair(tmp_path)
    monkeypatch.setattr(scrape_catalogue, "main", incomplete_scrape)
    with pytest.raises(ValueError, match="fresh scrape"):
        run(tmp_path, **options)
    with pytest.raises(RuntimeError, match="Scrape interrupted"):
        run(tmp_path, scrape=True, env_file=env_file, **options)
    assert calls == []
    monkeypatch.setattr(scrape_catalogue, "main", lambda **kwargs: _pair(tmp_path))
    summary = run(tmp_path, scrape=True, env_file=env_file, **options)
    assert summary["published_version"] == "saved-version"
    assert calls == [(tmp_path, "bucket", "feed-uploader")]
