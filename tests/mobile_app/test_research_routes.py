from decimal import Decimal
import json
import time

from mobile_app.server import create_app
from mobile_app.source_jobs import SourceScanJobs


class MarketSearch:
    def search(self, identifier, size=None, *, deadline=None, catalog_view=None):
        return {"status": "matched", "message": "ok", "inventory_id": None,
                "product": {"title": identifier, "variant_value": size}, "market": None, "catalog_view": catalog_view}


def test_research_market_route_requires_same_origin_header_and_bounds_body():
    client = create_app(market_search=MarketSearch()).test_client()
    assert client.get("/research").status_code == 200
    assert client.get("/assets/research.mjs").status_code == 200
    assert client.get("/assets/feed-market.mjs").mimetype == "text/javascript"
    assert client.get("/assets/feed.svg").mimetype == "image/svg+xml"
    assert client.get("/assets/market.svg").mimetype == "image/svg+xml"
    payload = {"identifier": "AB1234-100", "size": "9W"}
    assert client.post("/api/market-search", json=payload).status_code == 403
    assert client.post("/api/market-search", json=payload, headers={"X-Scan-Request": "1"}).json["product"]["variant_value"] == "9W"
    assert client.post("/api/market-search", json={**payload, "extra": 1}, headers={"X-Scan-Request": "1"}).status_code == 400
    for view in ("product", "catalog"):
        headers = {"X-Scan-Request": "1"}
        assert client.post("/api/market-search", json={**payload, "view": view}, headers=headers).status_code == 400
        catalog = client.post("/api/market-search", json={**payload, "size": None, "view": view}, headers=headers)
        assert catalog.json["catalog_view"] == view
    assert client.post("/api/market-search", data=b"x" * 1025, headers={"X-Scan-Request": "1"}).status_code == 400


def test_source_jobs_run_once_and_keep_nullable_money(tmp_path):
    calls = []
    def runner():
        calls.append(1)
        return [{"source": "launch", "name": "Test", "listed_price_cad": Decimal("119.99"), "profit_cad": None}]
    jobs = SourceScanJobs(launch_runner=runner, feed_snapshot=tmp_path / "absent.json")
    try:
        client = create_app(source_scans=jobs).test_client()
        assert client.get("/api/source-scans/the_feed").json["status"] == "unavailable"
        assert client.post("/api/source-scans/launch", json={"category": None}).status_code == 403
        response = client.post("/api/source-scans/launch", json={"category": None}, headers={"X-Scan-Request": "1"})
        assert response.status_code == 202
        job_id = response.json["id"]
        for _ in range(100):
            state = client.get(f"/api/source-scans/launch/{job_id}").json
            if state["status"] == "ready":
                break
            time.sleep(.01)
        assert state["result"]["items"][0]["listed_price_cad"] == "119.99"
        assert state["result"]["items"][0]["profit_cad"] is None
        assert calls == [1]
        assert client.get("/api/source-scans/launch/" + "0" * 32).status_code == 404
    finally:
        jobs.close()


def test_remote_feed_reader_is_read_only_and_fails_closed():
    items = [{"source": "the_feed", "name": "Test", "listed_price_cad": Decimal("19.95")}]
    jobs = SourceScanJobs(feed_reader=lambda: items)
    try:
        client = create_app(source_scans=jobs).test_client()
        response = client.get("/api/source-scans/the_feed")
        assert response.json["status"] == "ready"
        assert response.json["items"][0]["listed_price_cad"] == "19.95"
    finally:
        jobs.close()


def test_remote_feed_reader_exposes_utc_age_and_stale_status():
    reader_result = {"items": [{"source": "the_feed", "name": "Test"}],
                     "published_at": "2026-10-20T10:00:00Z", "stale": True}
    jobs = SourceScanJobs(feed_reader=lambda: reader_result)
    try:
        result = jobs.feed()
        assert result["status"] == "stale"
        assert result["published_at"] == "2026-10-20T10:00:00Z"
        assert result["stale"] is True
        assert result["items"][0]["name"] == "Test"
    finally:
        jobs.close()

    def failing_reader():
        raise RuntimeError("synthetic secret error")
    jobs = SourceScanJobs(feed_reader=failing_reader)
    try:
        result = jobs.feed()
        assert result["status"] == "unavailable"
        assert "secret" not in result["message"]
    finally:
        jobs.close()


def test_saved_source_read_failures_hide_storage_errors(caplog):
    class UnavailableHistory:
        def get(self, source, job_id):
            raise RuntimeError("password=DO-NOT-EXPOSE")

        def rank_launch(self, job_id, budget_cad):
            raise RuntimeError("password=DO-NOT-EXPOSE")

        def browse(self, source, *, after="", limit=20):
            raise RuntimeError("password=DO-NOT-EXPOSE")

    client = create_app(source_scans=UnavailableHistory()).test_client()
    job_id = "a" * 32
    assert client.get(f"/api/source-scans/launch/{job_id}").status_code == 503
    assert client.get("/api/source-scans/launch").status_code == 503
    ranked = client.post(f"/api/source-scans/launch/{job_id}/ranking",
                         json={"budget_cad": "100.00"}, headers={"X-Scan-Request": "1"})
    assert ranked.status_code == 503
    assert "DO-NOT-EXPOSE" not in ranked.text + caplog.text
