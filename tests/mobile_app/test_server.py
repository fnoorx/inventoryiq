import re
from urllib.parse import urljoin

import cv2
import numpy as np
import pytest
import zxingcpp

from mobile_app.server import MAX_IMAGE_BYTES, TEST_GTIN, create_app, render_barcode


HEADERS = {"X-Scan-Request": "1", "Origin": "http://localhost"}


@pytest.fixture
def client():
    app = create_app()
    app.config["TESTING"] = True
    return app.test_client()


def post_image(client, data, **kwargs):
    return client.post("/api/decode", data=data, content_type="image/png", headers=HEADERS, **kwargs)


def test_real_synthetic_print_barcode_decodes(client):
    image = client.get("/sample-barcode.png")
    assert image.status_code == 200
    assert image.mimetype == "image/png"
    response = post_image(client, image.data)
    assert response.status_code == 200
    assert response.json == {"codes": [{
        "gtin": TEST_GTIN, "format": "EAN13", "key": TEST_GTIN.zfill(14),
    }]}


def test_blank_image_returns_no_candidate(client):
    image = cv2.imencode(".png", np.full((100, 200, 3), 255, np.uint8))[1].tobytes()
    assert post_image(client, image).json == {"codes": []}


def test_multiple_real_barcodes_require_client_selection(client):
    values = [TEST_GTIN, "0040000000044"]
    rows = [render_barcode(value) for value in values]
    image = np.full((sum(row.shape[0] for row in rows) + 150, max(row.shape[1] for row in rows) + 100), 255, np.uint8)
    top = 50
    for row in rows:
        image[top:top + row.shape[0], 50:50 + row.shape[1]] = row
        top += row.shape[0] + 50
    response = post_image(client, cv2.imencode(".png", image)[1].tobytes())
    assert {code["gtin"] for code in response.json["codes"]} == set(values)


@pytest.mark.parametrize("data", [b"", b"not an image", b"\x89PNG\r\n\x1a\ninvalid"])
def test_bad_upload_is_rejected(client, data):
    response = post_image(client, data)
    assert response.status_code == 400
    assert response.json.get("error")


def test_oversized_upload_is_rejected_as_json(client):
    response = post_image(client, b"x" * (MAX_IMAGE_BYTES + 1))
    assert response.status_code == 413
    assert "4 MiB" in response.json["error"]


@pytest.mark.parametrize("headers", [
    {}, {"X-Scan-Request": "1", "Origin": "https://foreign.invalid"},
    {"X-Scan-Request": "1", "Sec-Fetch-Site": "cross-site"},
    {"X-Scan-Request": "1", "Origin": "https://localhost"},
])
def test_foreign_pages_cannot_drive_local_decoder(client, headers):
    response = client.post("/api/decode", data=b"anything", content_type="image/png", headers=headers)
    assert response.status_code == 403
    assert "Access-Control-Allow-Origin" not in response.headers


@pytest.mark.parametrize("path", ["/assets/../server.py", "/assets/server.py", "/assets/.env", "/.env"])
def test_source_credentials_and_business_endpoints_are_not_exposed(client, path):
    assert client.get(path).status_code == 404


def test_app_assets_and_print_target_are_served_without_external_dependencies(client):
    response = client.get("/")
    assert response.status_code == 200
    assert b"playsinline" in response.data
    for asset in ("app.js", "scan-state.mjs", "decode-response.mjs", "print.js", "styles.css", "manifest.webmanifest", "icon.svg"):
        assert client.get(f"/assets/{asset}").status_code == 200
    assert client.get("/assets/scan-state.mjs").mimetype == "text/javascript"
    assert client.get("/apple-touch-icon.png").mimetype == "image/png"
    assert client.get("/assets/manifest.webmanifest").json["display"] == "standalone"
    label = client.get("/print-test")
    assert b"TEST ONLY" in label.data and b"DO NOT SHIP" in label.data
    assert response.headers["Cache-Control"] == "no-store"
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]


def test_page_assets_and_relative_imports_share_a_cacheable_version(client):
    page = client.get("/inventory")
    entry = re.search(rb'src="(/assets/[0-9a-f]+/inventory\.mjs)"', page.data)[1].decode()
    stylesheet = urljoin(entry, "styles.css")
    assert stylesheet.encode() in page.data
    assert b'from "./purchase-tax.mjs"' in client.get(entry).data
    for asset in (entry, urljoin(entry, "purchase-tax.mjs"), stylesheet):
        response = client.get(asset)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "private, max-age=31536000, immutable"
    assert client.get("/assets/inventory.mjs").headers["Cache-Control"] == "no-store"
    assert client.get("/service-worker.js").headers["Cache-Control"] == "no-store"
    for asset in ("/assets/old-version/inventory.mjs", urljoin(entry, "server.py")):
        response = client.get(asset)
        assert response.status_code == 404
        assert response.headers["Cache-Control"] == "no-store"


def test_asset_version_changes_when_only_an_imported_module_changes(tmp_path, monkeypatch):
    from mobile_app import server

    monkeypatch.setattr(server, "STATIC_DIR", tmp_path)
    monkeypatch.setattr(server, "ASSETS", {"entry.mjs", "imported.mjs"})
    (tmp_path / "entry.mjs").write_text('import "./imported.mjs";')
    imported = tmp_path / "imported.mjs"
    imported.write_text("export const value = 1;")
    version = server.asset_version()
    assert server.asset_version() == version
    imported.write_text("export const value = 2;")
    assert server.asset_version() != version


def test_decoder_does_not_retain_images_or_create_storage(client, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    before = set(tmp_path.iterdir())
    image = client.get("/sample-barcode.png")
    assert post_image(client, image.data).status_code == 200
    assert set(tmp_path.iterdir()) == before


def test_preview_proxy_accepts_https_phone_origin():
    client = create_app(trust_preview_proxy=True).test_client()
    png = client.get("/sample-barcode.png", environ_overrides={"REMOTE_ADDR": "127.0.0.1"}).data
    response = client.post(
        "/api/decode", data=png, content_type="image/png",
        base_url="http://phone-lab.trycloudflare.com",
        headers={"X-Scan-Request": "1", "Origin": "https://phone-lab.trycloudflare.com", "X-Forwarded-Proto": "https"},
        environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
    )
    assert response.status_code == 200
    assert response.json["codes"][0]["gtin"] == TEST_GTIN


def test_normal_server_does_not_trust_forwarded_scheme(client):
    response = client.post(
        "/api/decode", data=b"not reached", content_type="image/png",
        headers={"X-Scan-Request": "1", "Origin": "https://localhost", "X-Forwarded-Proto": "https"},
    )
    assert response.status_code == 403


def test_preview_rejects_non_loopback_even_with_spoofed_client_ip():
    client = create_app(trust_preview_proxy=True).test_client()
    response = client.get("/", headers={"X-Forwarded-For": "127.0.0.1"}, environ_overrides={"REMOTE_ADDR": "192.168.1.20"})
    assert response.status_code == 403


def test_preview_does_not_trust_forwarded_host():
    client = create_app(trust_preview_proxy=True).test_client()
    response = client.post(
        "/api/decode", data=b"not reached", content_type="image/png",
        headers={"X-Scan-Request": "1", "Origin": "https://foreign.invalid", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "foreign.invalid"},
        environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
    )
    assert response.status_code == 403


def test_malformed_origin_is_rejected(client):
    response = client.post("/api/decode", headers={"X-Scan-Request": "1", "Origin": "http://["})
    assert response.status_code == 403
