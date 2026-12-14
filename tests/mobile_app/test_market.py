import base64
from copy import deepcopy
from decimal import Decimal
import json
import subprocess
from types import SimpleNamespace

import pytest

from mobile_app.market import StockxSellerMarket
from mobile_app.server import create_app
from mobile_app.stockx_browser import OrcaStockxBrowser
from services.stockx_market_history import MarketHistoryError


PID = "11111111-1111-4111-8111-111111111111"
VID = "22222222-2222-4222-8222-222222222222"
OTHER = "33333333-3333-4333-8333-333333333333"
GTIN = "0040000000013"
IMAGE = "https://images.stockx.com/images/Synthetic-Test-Product.jpg?w=480"
PRODUCT = {"gtin": GTIN, "product_id": PID, "variant_id": VID, "variant_value": "9W",
           "title": "Synthetic test shoe", "stockx_url": "https://stockx.com/synthetic-test-shoe"}
HEADERS = {"X-Scan-Request": "1", "Origin": "http://localhost"}


def raw_market(scope="size"):
    variables = {"market": "CA", "viewerContext": "SELLER", "currencyCode": "CAD",
                 "condition": "new-and-verified", "isVariant": scope == "size"}
    scope_id = VID if scope == "size" else PID
    root_key = "variant" if scope == "size" else "product"
    cards = {"statistics": {"cards": [
        {"cardType": "PERIOD_STATS", "primaryData": {"context": {"format": "currency", "value": "99.00", "currency": "CAD"}}},
        {"cardType": "SALES_COUNT", "primaryData": {"context": {"format": "number", "value": "1", "currency": None}}},
    ]}}
    # Identical visible details can represent two separate sales. No synthetic
    # sale ID or deduplication by value/date is allowed for this source.
    node = {"amount": "100.01", "createdAt": "2026-10-01T04:00:00Z", "orderType": "STANDARD",
            "associatedVariant": {"id": VID, "product": {"id": PID}, "sizeChart": {"baseSize": "9W"}}}
    sales = {"sales": {"edges": [{"node": node}, {"node": deepcopy(node)}]}}
    def reply(operation, market, id_field):
        return {"operation": operation, "variables": {**variables, id_field: scope_id}, "status": 200,
                "text": json.dumps({"data": {root_key: {"id": scope_id, "market": market}}})}
    return {"product_id": PID, "viewer_context": "SELLER", "currency": "CAD", "market": "CA", "image_url": IMAGE,
            "fetched_at": "2026-11-02T12:00:00Z", "replies": [reply("GetProductMarketCards", cards, "id"),
            reply("GetProductMarketSalesByCondition", sales, "productId")]}


def reader(data=None):
    calls = []
    def read(product, scope):
        calls.append((deepcopy(product), scope))
        return deepcopy(data if data is not None else raw_market(scope))
    return StockxSellerMarket(SimpleNamespace(read=read, close=lambda: None)), calls


def change_sales(data, transform):
    reply = data["replies"][1]
    payload = json.loads(reply["text"])
    market = next(iter(payload["data"].values()))["market"]
    transform(market["sales"]["edges"])
    reply["text"] = json.dumps(payload)


def test_live_shape_keeps_anonymous_rows_and_stockx_summary_separate_from_observed_average():
    market, calls = reader()
    result = market.lookup(PRODUCT, "size")
    assert result["status"] == "partial" and result["viewer_context"] == "SELLER"
    assert result["sales_count"] is result["average_sale_price"] is None
    assert result["stockx_summary"]["sales_count"] == 1
    assert result["stockx_summary"]["average_sale_price"] == Decimal("99.00")
    assert result["observed_sales_count"] == 2 and result["observed_average_sale_price"] == Decimal("100.01")
    assert result["last_90_days"]["observed_sales_count"] == 2
    assert result["last_90_days"]["observed_average_sale_price"] == Decimal("100.01")
    assert result["last_90_days"]["sales_count"] is None
    assert all(sale["sale_id"] is None for sale in result["sales"])
    assert result["monthly_sales"][0]["observed_sales_count"] == 2
    assert result["monthly_sales"][0]["sales_count"] is None
    assert result["image_url"] == IMAGE and result["sales"][0]["size"] == "9W"
    assert calls == [(PRODUCT, "size")]


def test_cache_is_scoped_by_product_and_variant_and_returns_independent_results():
    market, calls = reader()
    result = market.lookup(PRODUCT, "size")
    result["sales"].clear()
    assert len(market.lookup(PRODUCT, "size")["sales"]) == 2
    product_result = market.lookup(PRODUCT, "product")
    assert product_result["scope"] == "product" and product_result["variant_id"] is None
    assert len(calls) == 2


def test_product_scoped_response_uses_verified_root_when_sale_nodes_omit_redundant_product():
    data = raw_market("product")
    change_sales(data, lambda edges: [edge["node"]["associatedVariant"].pop("product") for edge in edges])
    market, _ = reader(data)
    assert market.lookup(PRODUCT, "product")["observed_sales_count"] == 2


@pytest.mark.parametrize("variables", [
    {"viewerContext": "BUYER"}, {"currencyCode": "USD"}, {"market": "US"},
    {"condition": "used"}, {"isVariant": False}, {"productId": OTHER},
])
def test_no_buyer_other_market_or_other_scope_fallback(variables):
    data = raw_market()
    data["replies"][1]["variables"].update(variables)
    market, _ = reader(data)
    with pytest.raises(MarketHistoryError):
        market.lookup(PRODUCT, "size")


@pytest.mark.parametrize("change", [
    lambda edges: edges[0]["node"].update(amount=None),
    lambda edges: edges[0]["node"].update(amount="0"),
    lambda edges: edges[0]["node"].update(amount="NaN"),
    lambda edges: edges[0]["node"].update(amount="100.001"),
    lambda edges: edges[0]["node"].update(createdAt="2026-10-01T04:00:00"),
    lambda edges: edges[0]["node"]["associatedVariant"].update(id=OTHER),
    lambda edges: edges[0]["node"]["associatedVariant"]["product"].update(id=OTHER),
])
def test_uncertain_rows_stop_calculations_instead_of_defaulting_or_dropping_prices(change):
    data = raw_market()
    change_sales(data, change)
    market, _ = reader(data)
    with pytest.raises(MarketHistoryError):
        market.lookup(PRODUCT, "size")


def test_failed_history_keeps_verified_image_and_summary_but_no_fake_zero_or_failure_cache():
    data = raw_market()
    data["replies"][1].update(status=403, text=None)
    market, calls = reader(data)
    result = market.lookup(PRODUCT, "size")
    assert result["status"] == "unavailable" and result["observed_sales_count"] is None
    assert result["image_url"] == IMAGE and result["stockx_summary"]["sales_count"] == 1
    market.lookup(PRODUCT, "size")
    assert len(calls) == 2


def test_graphql_errors_cannot_be_treated_as_empty_history():
    data = raw_market()
    data["replies"][1]["text"] = json.dumps({"errors": [{"message": "synthetic-private-token"}]})
    market, _ = reader(data)
    result = market.lookup(PRODUCT, "size")
    assert result["status"] == "unavailable" and "synthetic-private-token" not in str(result)


def test_missing_summary_does_not_block_sales_or_image():
    data = raw_market()
    data["replies"][0].update(status=500, text=None)
    market, _ = reader(data)
    result = market.lookup(PRODUCT, "size")
    assert result["status"] == "partial" and result["stockx_summary"] is None and result["image_url"] == IMAGE


def app_client(market=None, catalog=None):
    return create_app(market=market, catalog=catalog or SimpleNamespace(lookup=lambda gtin: {
        "status": "matched", "product": PRODUCT, "gtin": gtin})).test_client()


def test_endpoint_reuses_catalog_identity_serializes_decimal_and_defaults_no_live_browser():
    market, calls = reader()
    response = app_client(market).post("/api/market", json={"gtin": GTIN, "scope": "size"}, headers=HEADERS)
    assert response.status_code == 200
    assert response.json["gtin"] == GTIN and response.json["sales"][0]["price"] == "100.01"
    assert response.json["last_90_days"]["observed_sales_count"] == 2
    assert response.json["last_90_days"]["observed_average_sale_price"] == "100.01"
    assert calls == [(PRODUCT, "size")]
    assert app_client().post("/api/market", json={"gtin": GTIN, "scope": "size"}, headers=HEADERS).status_code == 503


@pytest.mark.parametrize("body", [
    {"gtin": GTIN, "scope": "size", "url": "https://evil.test"}, {"gtin": GTIN, "scope": []},
    {"gtin": GTIN, "scope": "buyer"}, {"gtin": "123", "scope": "size"},
    {"gtin": GTIN, "scope": "size", "variant_id": OTHER}, None,
])
def test_endpoint_rejects_untrusted_urls_identifiers_and_malformed_requests(body):
    market = SimpleNamespace(lookup=lambda *_: pytest.fail("must not read"))
    assert app_client(market).post("/api/market", json=body, headers=HEADERS).status_code == 400


def test_origin_and_preview_auth_protect_market_endpoint_and_private_browser_script():
    client = app_client()
    assert client.post("/api/market", json={"gtin": GTIN, "scope": "size"}, headers={**HEADERS, "Origin": "https://evil.test"}).status_code == 403
    assert client.get("/assets/stockx-market-browser.js").status_code == 404
    from mobile_app.preview_auth import protect_preview
    app = create_app()
    protect_preview(app, "654321")
    assert app.test_client().post("/api/market", json={"gtin": GTIN, "scope": "size"}, base_url="https://phone-preview.test",
                                  headers={"X-Scan-Request": "1", "Origin": "https://phone-preview.test"}).status_code == 401
    policy = client.get("/").headers["Content-Security-Policy"]
    assert "https://images.stockx.com" in policy and "connect-src 'self'" in policy


def test_unmatched_barcode_cannot_drive_browser_and_provider_errors_are_sanitized():
    market = SimpleNamespace(lookup=lambda *_: pytest.fail("must not read"))
    client = app_client(market, SimpleNamespace(lookup=lambda _: {"status": "not_found", "product": None}))
    assert client.post("/api/market", json={"gtin": GTIN, "scope": "size"}, headers=HEADERS).status_code == 422
    def fail(*args):
        raise RuntimeError("synthetic-private-token")
    response = app_client(SimpleNamespace(lookup=fail)).post("/api/market", json={"gtin": GTIN, "scope": "size"}, headers=HEADERS)
    assert response.status_code == 503 and "synthetic-private-token" not in response.text


def test_browser_transport_uses_owned_tab_fixed_queries_and_no_shell_or_credential_export():
    calls = []
    raw = raw_market()
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[1:3] == ["tab", "create"]:
            value = {"browserPageId": "owned-test-page"}
        elif argv[1] == "eval":
            expression = argv[argv.index("--expression") + 1]
            code = base64.b64decode(expression.split("'")[1]).decode()
            assert "viewerContext: 'SELLER'" in code and "currencyCode: 'CAD'" in code
            assert "document.cookie" not in code and "localStorage" not in code and "Authorization" not in code
            assert "GetProductMarketCards" in code and "GetProductMarketSalesByCondition" in code
            assert '"product_id": "' + PID in code and '"variant_id": "' + VID in code
            value = {"result": json.dumps(raw)}
        else:
            value = {}
        return SimpleNamespace(returncode=0, stdout=json.dumps({"ok": True, "result": value}))
    browser = OrcaStockxBrowser(command="synthetic-orca", run=run)
    assert browser.read(PRODUCT, "size") == raw
    assert calls[0][0][1:3] == ["tab", "create"]
    assert all("shell" not in kwargs for _, kwargs in calls)
    assert all("--page" not in argv or argv[argv.index("--page") + 1] == "owned-test-page" for argv, _ in calls)
    browser.close()
    assert calls[-1][0][1:3] == ["tab", "close"]


def test_browser_recreates_its_own_tab_if_orca_closed_it():
    created = []
    checks = 0
    def run(argv, **kwargs):
        nonlocal checks
        if argv[1:3] == ["tab", "create"]:
            page_id = f"owned-test-page-{len(created) + 1}"
            created.append(page_id)
            value = {"browserPageId": page_id}
        elif argv[1:3] == ["tab", "list"]:
            checks += 1
            value = {"tabs": [{"browserPageId": created[0]}] if checks == 1 else []}
        elif argv[1] == "eval":
            value = {"result": json.dumps(raw_market())}
        else:
            value = {}
        return SimpleNamespace(returncode=0, stdout=json.dumps({"ok": True, "result": value}))
    browser = OrcaStockxBrowser(command="synthetic-orca", run=run)
    assert browser.read(PRODUCT, "size") == raw_market()
    assert browser.read(PRODUCT, "size") == raw_market()
    assert created == ["owned-test-page-1"]
    assert browser.read(PRODUCT, "size") == raw_market()
    assert created == ["owned-test-page-1", "owned-test-page-2"]
    assert browser.page_id == "owned-test-page-2"


@pytest.mark.parametrize("url", ["https://evil.test/x", "https://stockx.com/search?s=x", "https://user@stockx.com/x", "http://stockx.com/x", "https://stockx.com/x#fragment"])
def test_browser_rejects_arbitrary_urls_before_any_command(url):
    browser = OrcaStockxBrowser(run=lambda *a, **k: pytest.fail("must not run"))
    with pytest.raises(MarketHistoryError):
        browser.read({**PRODUCT, "stockx_url": url}, "size")


def test_browser_timeout_does_not_expose_raw_command_or_error():
    def fail(*a, **k):
        raise subprocess.TimeoutExpired("synthetic-private-token", 1)
    with pytest.raises(MarketHistoryError) as error:
        OrcaStockxBrowser(run=fail).read(PRODUCT, "size")
    assert "synthetic-private-token" not in str(error.value)
