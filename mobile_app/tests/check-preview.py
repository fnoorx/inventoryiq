"""Verify the running password preview without printing cookies or passwords."""

import http.cookiejar
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from mobile_app.preview import load_password
from mobile_app.server import render_barcode
import cv2


base = sys.argv[1].rstrip("/")
if not base.startswith("https://") or urllib.parse.urlsplit(base).hostname is None or not urllib.parse.urlsplit(base).hostname.endswith(".trycloudflare.com"):
    raise SystemExit("Expected the temporary HTTPS preview URL.")
jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

with opener.open(base + "/", timeout=20) as response:
    assert urllib.parse.urlsplit(response.url).path == "/preview-login"
    page = response.read()
    assert b"Enter your preview password" in page
    token = re.search(rb'name="csrf_token" value="([^"]+)"', page)[1].decode()
print("Unauthenticated browser reaches local password login, not Cloudflare email login.")

try:
    opener.open(urllib.request.Request(base + "/api/decode", data=b"not decoded"), timeout=20)
except urllib.error.HTTPError as response:
    assert response.code == 401 and json.load(response)["sign_in_required"] is True
else:
    raise AssertionError("Unauthenticated image request was not blocked.")
print("Unauthenticated scanner API is blocked.")

request = urllib.request.Request(base + "/preview-login",
    data=urllib.parse.urlencode({"password": load_password(), "csrf_token": token}).encode(), headers={"Origin": "null"})
with opener.open(request, timeout=20) as response:
    assert urllib.parse.urlsplit(response.url).path == "/"
    assert b"Start camera" in response.read()
print("Browser-style Origin:null password form reaches scanner; secret is not printed.")

if "--check-inventory-readonly" in sys.argv[2:]:
    import uuid
    for path in ("/inventory", "/assets/inventory.mjs", "/assets/purchase-tax.mjs"):
        with opener.open(base + path, timeout=20) as response:
            assert response.status == 200
    with opener.open(base + "/api/inventory", timeout=20) as response:
        before = json.load(response)
        assert before["mode"] == "local_test" and isinstance(before["units"], list)
        assert {"S4", "S5", "S6", "S3", "S2", "S1", "S7"}.issubset(before["purchase_sources"])
        print("Purchased from order:", ", ".join(before["purchase_sources"]))
    payload = {"request_id": str(uuid.uuid4()), "product_name": "SYNTHETIC READ-ONLY REVIEW",
               "style_code": "TEST-REVIEW-001", "size": "9W", "size_system": "US women",
               "retailer": "Test only", "location": "TEST", "purchase_date": "2026-10-30",
               "item_type": "Footwear", "currency": "CAD", "price_paid": "94.00",
               "total_cost": "106.22", "quantity": 2, "gtin": ""}
    request = urllib.request.Request(base + "/api/intake/review", data=json.dumps(payload).encode(),
        headers={"Origin": base, "Content-Type": "application/json", "X-Scan-Request": "1"})
    with opener.open(request, timeout=20) as response:
        reviewed = json.load(response)
        assert reviewed["batch_total_cost"] == "212.44" and reviewed["review_token"]
    for size, mode, expected in (("6Y", "auto", "105.00"), ("6.5Y", "auto", "113.00"), ("7Y", "gst", "105.00")):
        body = {**payload, "request_id": str(uuid.uuid4()), "size": size, "price_paid": "100.00",
                "total_cost": "", "tax_mode": mode, "cost_mode": "auto", "receipt_reference": "SYNTHETIC-REVIEW-ONLY"}
        request = urllib.request.Request(base + "/api/intake/review", data=json.dumps(body).encode(),
            headers={"Origin": base, "Content-Type": "application/json", "X-Scan-Request": "1"})
        with opener.open(request, timeout=20) as response:
            result = json.load(response)
            assert result["purchase"]["total_cost"] == expected
            assert result["purchase"]["receipt_reference"] == body["receipt_reference"]
    with opener.open(base + "/api/inventory", timeout=20) as response:
        assert json.load(response) == before
    print("Authenticated inventory, source dropdown data, youth tax boundary, manual GST and receipt review work; no units created.")

if "--check-stock-readonly" in sys.argv[2:]:
    for path in ("/stock", "/assets/stock.mjs"):
        with opener.open(base + path, timeout=20) as response:
            assert response.status == 200
    with opener.open(base + "/api/stock", timeout=20) as response:
        original = json.load(response)
        assert original["mode"] == "local_test" and original["read_only"] is True
    if original["units"]:
        unit = original["units"][0]
        with opener.open(base + "/api/stock?" + urllib.parse.urlencode({"query": unit["inventory_id"]}), timeout=20) as response:
            found = json.load(response)
            assert found["matched"] == 1 and found["units"][0] == unit
    with opener.open(base + "/api/stock", timeout=20) as response:
        assert json.load(response) == original
    print("Protected inventory search reads existing test pairs by ID; before/after replies agree, no purchases submitted.")

with opener.open(base + "/assets/product-lookup.mjs", timeout=20) as response:
    assert response.status == 200
with opener.open(base + "/print-test.pdf", timeout=20) as response:
    from pypdf import PdfReader
    from io import BytesIO
    assert "attachment" in response.headers.get("Content-Disposition", "")
    pdf = PdfReader(BytesIO(response.read()))
    assert len(pdf.pages) == 1 and tuple(float(value) for value in pdf.pages[0].mediabox[2:]) == (288, 432)
    print("Authenticated 4x6 test PDF downloads as one exact-size page.")
if "--check-catalog-unconfigured" in sys.argv[2:] or "--check-catalog-auth-error" in sys.argv[2:]:
    request = urllib.request.Request(base + "/api/lookup", data=b'{"gtin":"0040000000013"}',
        headers={"Origin": base, "Content-Type": "application/json", "X-Scan-Request": "1"})
    try:
        opener.open(request, timeout=20)
    except urllib.error.HTTPError as response:
        data = json.load(response)
        expected = "authorization is unavailable or expired" if "--check-catalog-auth-error" in sys.argv[2:] else "not configured"
        assert response.code == 503 and expected in data["error"]
        assert not data.get("sign_in_required")
    else:
        raise AssertionError("Expected the catalog to report its configured authorization state.")
    print("Catalog endpoint reports its credential/auth state clearly; preview login stays valid.")

if "--check-catalog-live" in sys.argv[2:] or "--check-market-live" in sys.argv[2:]:
    request = urllib.request.Request(base + "/api/lookup", data=b'{"gtin":"0040000000013"}',
        headers={"Origin": base, "Content-Type": "application/json", "X-Scan-Request": "1"})
    with opener.open(request, timeout=40) as response:
        data = json.load(response)
        assert data["status"] == "matched" and data["gtin"] == "0040000000013"
        product = data["product"]
        assert product["style_code"] == "ZZ0003-903" and product["variant_value"] == "9W"
        assert product["size_system"] == "us w"
        assert not any(key in product for key in ("access_token", "refresh_token", "Authorization", "x-api-key"))
        print("Authenticated phone endpoint matches real StockX product:", product["title"], product["variant_value"], product["size_system"])

if "--check-market-live" in sys.argv[2:]:
    from datetime import datetime, timedelta
    from decimal import Decimal, ROUND_HALF_UP
    with opener.open(base + "/assets/seller-market.mjs", timeout=20) as response:
        assert response.status == 200
    for scope in ("size", "product"):
        request = urllib.request.Request(base + "/api/market", data=json.dumps({"gtin": "0040000000013", "scope": scope}).encode(),
            headers={"Origin": base, "Content-Type": "application/json", "X-Scan-Request": "1"})
        with opener.open(request, timeout=65) as response:
            report = json.load(response)
        assert report["viewer_context"] == "SELLER" and report["currency"] == "CAD" and report["market"] == "CA"
        assert report["scope"] == scope and report["product_id"] == product["product_id"]
        assert report["variant_id"] == (product["variant_id"] if scope == "size" else None)
        assert report["status"] == "partial" and report["observed_sales_count"] == len(report["sales"]) > 0
        assert report["sales_count"] is None and all(month["sales_count"] is None for month in report["monthly_sales"])
        recent = report["last_90_days"]
        end = datetime.fromisoformat(report["fetched_at"])
        start = end - timedelta(days=90)
        included = [sale for sale in report["sales"] if start <= datetime.fromisoformat(sale["sold_at"]) < end]
        assert recent["window_start"] == start.isoformat() and recent["window_end"] == end.isoformat()
        assert recent["complete"] is False and recent["sales_count"] is None
        assert recent["observed_sales_count"] == len(included)
        expected_average = (sum((Decimal(sale["price"]) for sale in included), Decimal("0")) / len(included)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP) if included else None
        assert recent["observed_average_sale_price"] == (str(expected_average) if expected_average is not None else None)
        image = urllib.parse.urlsplit(report["image_url"])
        assert image.scheme == "https" and image.netloc == "images.stockx.com" and image.path.startswith("/images/")
        # Images load directly in the browser, without the app's session cookie.
        # Verify their actual display in the browser UI check, not via urllib's
        # non-browser user agent (which the image host can reject).
        print(f"Authenticated Seller View {scope}: {len(included)} sales seen in 90 days, avg CAD {expected_average}; "
              f"{len(report['sales'])} returned sales and verified image URL.")

if "--check-research-live" in sys.argv[2:]:
    with opener.open(base + "/research", timeout=20) as response:
        assert b"InventoryIQ" in response.read()
    with opener.open(base + "/assets/research.mjs", timeout=20) as response:
        assert response.status == 200
    request = urllib.request.Request(base + "/api/market-search",
        data=json.dumps({"identifier": "ZZ0003-903", "size": "9W"}).encode(),
        headers={"Origin": base, "Content-Type": "application/json", "X-Scan-Request": "1"})
    with opener.open(request, timeout=65) as response:
        result = json.load(response)
    assert result["status"] == "matched" and result["product"]["style_code"] == "ZZ0003-903"
    assert result["product"]["variant_value"] == "9W"
    assert result["market"]["viewer_context"] == "SELLER" and result["market"]["currency"] == "CAD"
    assert result["market"]["scope"] == "size" and result["market"]["status"] == "partial"
    with opener.open(base + "/api/source-scans/the_feed", timeout=20) as response:
        feed = json.load(response)
    assert feed["status"] in {"ready", "unavailable"}
    print("InventoryIQ Research: exact style/size Seller View search and FEED result state read successfully.")

if "--check-feed-live" in sys.argv[2:]:
    with opener.open(base + "/api/source-scans/the_feed", timeout=20) as response:
        feed = json.load(response)
    assert feed["status"] == "ready" and len(feed["items"]) == 266
    assert sum(item["change_type"] == "new" for item in feed["items"]) == 14
    assert sum(item["change_type"] == "price_change" for item in feed["items"]) == 2
    assert all(item["source"] == "the_feed" for item in feed["items"])
    print("Protected FEED research endpoint reads 266 sanitized PC products: 14 new, 2 price changes.")

png = cv2.imencode(".png", render_barcode("0012345678905"))[1].tobytes()
for delay in (0, 8):
    time.sleep(delay)
    request = urllib.request.Request(base + "/api/decode", data=png,
        headers={"Origin": base, "Content-Type": "image/png", "X-Scan-Request": "1"})
    with opener.open(request, timeout=20) as response:
        assert json.load(response)["codes"][0]["gtin"] == "0012345678905"
    print(f"Authenticated synthetic scan succeeds after {delay} seconds; no new login.")
