from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mobile_app.market import StockxSellerMarket
from mobile_app.market_protocol import encode_message, parse_request, parse_result, request_message, result_message
from mobile_app.market_queue import SqsMarketBrowser, SqsSellerMarket, configured_market
from services.stockx_market_history import MarketHistoryError


NOW = datetime(2026, 11, 3, 12, tzinfo=timezone.utc)
PID = "11111111-1111-4111-8111-111111111111"
VID = "22222222-2222-4222-8222-222222222222"
OTHER = "33333333-3333-4333-8333-333333333333"
PRODUCT = {"product_id": PID, "variant_id": VID, "variant_value": "9W", "stockx_url": "https://stockx.com/test-shoe"}
REQUEST_QUEUE = "https://sqs.ca-central-1.amazonaws.com/123456789012/market-request"
RESULT_QUEUE = "https://sqs.ca-central-1.amazonaws.com/123456789012/market-result"


def raw_market(scope="size"):
    variables = {"market": "CA", "viewerContext": "SELLER", "currencyCode": "CAD",
                 "condition": "new-and-verified", "isVariant": scope == "size"}
    root, identifier = ("variant", VID) if scope == "size" else ("product", PID)
    node = {"amount": "100.01", "createdAt": (NOW - timedelta(days=1)).isoformat(),
            "associatedVariant": {"id": VID, "product": {"id": PID}, "sizeChart": {"baseSize": "9W"}}}
    def reply(operation, field, market):
        return {"operation": operation, "variables": {field: identifier, **variables}, "status": 200,
                "text": json.dumps({"data": {root: {"id": identifier, "market": market}}})}
    return {"product_id": PID, "image_url": None, "viewer_context": "SELLER", "currency": "CAD", "market": "CA",
            "fetched_at": NOW.isoformat(), "replies": [
                reply("GetProductMarketCards", "id", {"statistics": {"cards": []}}),
                reply("GetProductMarketSalesByCondition", "productId", {"sales": {"edges": [{"node": node}, {"node": deepcopy(node)}]}})]}


def request(scope="size"):
    return request_message(PRODUCT, scope, now=NOW)


def test_versioned_protocol_roundtrip_retains_partial_exact_money_and_anonymous_rows():
    original = request()
    result = result_message(original, raw_market(), now=NOW)
    assert parse_request(encode_message(original), now=NOW) == original
    assert parse_result(encode_message(result), original, now=NOW) == result
    report = StockxSellerMarket(SimpleNamespace(read=lambda *_: result["raw"])).lookup(PRODUCT, "size")
    assert report["observed_average_sale_price"] == Decimal("100.01")
    assert report["observed_sales_count"] == 2
    assert report["sales_count"] is report["average_sale_price"] is None
    assert [sale["sale_id"] for sale in report["sales"]] == [None, None]


def test_product_request_removes_variant_context_and_has_independent_scope():
    product_request = request("product")
    assert product_request["product"]["variant_id"] is product_request["product"]["variant_value"] is None
    result = result_message(product_request, raw_market("product"), now=NOW)
    assert parse_result(result, product_request, now=NOW)["scope"] == "product"
    with pytest.raises(MarketHistoryError):
        parse_result(result, request(), now=NOW)


@pytest.mark.parametrize("mutate", [
    lambda value: value.update(version=2), lambda value: value.update(version=True),
    lambda value: value.update(scope="buyer"), lambda value: value.update(request_id="bad"),
    lambda value: value.update(expires_at=(NOW + timedelta(minutes=2)).isoformat()),
    lambda value: value.update(created_at=(NOW + timedelta(seconds=10)).isoformat()),
    lambda value: value["product"].update(stockx_url="https://example.test/steal"),
    lambda value: value["product"].update(stockx_url="https://stockx.com/login"),
    lambda value: value["product"].update(variant_id=None), lambda value: value["product"].update(variant_value=""),
    lambda value: value["product"].update(cookie="secret"),
])
def test_malformed_requests_fail_before_worker_browser(mutate):
    value = request()
    mutate(value)
    with pytest.raises(MarketHistoryError):
        parse_request(value, now=NOW)


def test_expired_request_and_oversize_message_rejected():
    with pytest.raises(MarketHistoryError):
        parse_request(request(), now=NOW + timedelta(seconds=26))
    with pytest.raises(MarketHistoryError):
        encode_message({"value": "x" * 200_000})


@pytest.mark.parametrize("field,value", [("request_id", OTHER), ("product_id", OTHER),
    ("variant_id", OTHER), ("scope", "product"), ("version", True), ("status", "complete"),
    ("fetched_at", (NOW - timedelta(days=1)).isoformat())])
def test_wrong_result_identity_scope_or_freshness_is_never_accepted(field, value):
    original = request()
    result = result_message(original, raw_market(), now=NOW)
    result[field] = value
    with pytest.raises(MarketHistoryError):
        parse_result(result, original, now=NOW)


@pytest.mark.parametrize("change", [
    lambda raw: raw.update(currency="USD"), lambda raw: raw.update(product_id=OTHER),
    lambda raw: raw["replies"][1]["variables"].update(viewerContext="BUYER"),
    lambda raw: raw["replies"][1]["variables"].update(productId=OTHER),
    lambda raw: raw["replies"][1].update(status=403, text=None),
    lambda raw: raw.update(fetched_at=(NOW - timedelta(minutes=1)).isoformat()),
    lambda raw: raw.update(headers={"Cookie": "private"}),
])
def test_invalid_raw_source_and_unavailable_history_cannot_be_published_as_ok(change):
    raw = raw_market()
    change(raw)
    with pytest.raises(MarketHistoryError):
        result_message(request(), raw, now=NOW)


def test_unavailable_result_has_no_sales_or_provider_error_text():
    original = request()
    result = result_message(original, now=NOW)
    assert parse_result(result, original, now=NOW)["raw"] is None
    assert result["status"] == "unavailable"
    with pytest.raises(MarketHistoryError):
        parse_result(result_message(original, raw_market(), now=NOW), now=NOW)


def queued_source(*, status="ok", wrong_first=False):
    client = Mock()
    sent = []
    client.send_message.side_effect = lambda **kwargs: sent.append(parse_request(kwargs["MessageBody"], now=NOW))
    def receive(**kwargs):
        assert kwargs["QueueUrl"] == RESULT_QUEUE
        response = result_message(sent[0], raw_market() if status == "ok" else None, now=NOW)
        if wrong_first and client.receive_message.call_count == 1:
            response["request_id"] = OTHER
        return {"Messages": [{"ReceiptHandle": "synthetic-receipt", "Body": encode_message(response)}]}
    client.receive_message.side_effect = receive
    bridge = SqsMarketBrowser(client, REQUEST_QUEUE, RESULT_QUEUE, monotonic=lambda: 0, now=lambda: NOW)
    return SqsSellerMarket(bridge), client


def test_queue_source_discards_wrong_reply_then_validates_and_caches_matching_result():
    market, client = queued_source(wrong_first=True)
    assert market.lookup(PRODUCT, "size")["observed_average_sale_price"] == Decimal("100.01")
    assert client.receive_message.call_count == 2
    assert client.delete_message.call_count == 2
    market.lookup(PRODUCT, "size")
    assert client.send_message.call_count == 1
    assert client.send_message.call_args.kwargs["QueueUrl"] == REQUEST_QUEUE
    market.close()
    client.close.assert_called_once()


def test_barcode_and_exact_style_routes_share_verified_queue_source():
    from mobile_app.server import create_app
    from mobile_app.market_search import StockxStyleMarketSearch
    market, client = queued_source()
    def read(path, params=None):
        if path == "/catalog/search":
            return {"products": [{"styleId": "TEST-001", "productId": PID}]}
        if path.endswith("/variants"):
            return [{"variantId": VID, "variantValue": "9W"}]
        return {"productId": PID, "styleId": "TEST-001", "title": "Test shoe", "urlKey": "test-shoe"}
    app = create_app(market=market, market_search=StockxStyleMarketSearch(read_json=read, seller_market=market),
                     catalog=SimpleNamespace(lookup=lambda _: {"status": "matched", "product": PRODUCT}))
    api = app.test_client()
    headers = {"X-Scan-Request": "1", "Origin": "http://localhost"}
    barcode = api.post("/api/market", json={"gtin": "0040000000013", "scope": "size"}, headers=headers)
    style = api.post("/api/market-search", json={"identifier": "TEST-001", "size": "9W"}, headers=headers)
    assert barcode.status_code == style.status_code == 200
    assert barcode.json["observed_average_sale_price"] == style.json["market"]["observed_average_sale_price"] == "100.01"
    assert barcode.json["sales_count"] is style.json["market"]["sales_count"] is None
    assert client.send_message.call_count == 1


def test_unavailable_worker_is_an_error_and_not_zero_demand():
    market, client = queued_source(status="unavailable")
    with pytest.raises(MarketHistoryError, match="unavailable"):
        market.lookup(PRODUCT, "size")
    assert market.cache == {}


def test_worker_timeout_has_bounded_calls_and_never_returns_data():
    client = Mock(receive_message=Mock(return_value={}))
    ticks = iter([0, 0, 5, 10, 15, 20, 23])
    source = SqsMarketBrowser(client, REQUEST_QUEUE, RESULT_QUEUE, monotonic=lambda: next(ticks), now=lambda: NOW)
    with pytest.raises(MarketHistoryError, match="in time"):
        source.read(PRODUCT, "size")
    assert client.receive_message.call_count == 5


def test_gateway_deadline_shrinks_queue_request_and_exhausted_budget_never_sends():
    client = Mock(receive_message=Mock(return_value={}))
    source = SqsMarketBrowser(client, REQUEST_QUEUE, RESULT_QUEUE, monotonic=lambda: 0, now=lambda: NOW)
    with pytest.raises(MarketHistoryError, match="time limit"):
        source.read_with_deadline(PRODUCT, "size", 6)
    client.send_message.assert_not_called()
    with pytest.raises(MarketHistoryError, match="in time"):
        source.read_with_deadline(PRODUCT, "size", 12)
    sent = parse_request(client.send_message.call_args.kwargs["MessageBody"], now=NOW)
    assert (datetime.fromisoformat(sent["expires_at"]) - NOW).total_seconds() == 10


def test_busy_lookup_is_immediate_without_queued_wait():
    market, client = queued_source()
    market.lookup_lock.acquire()
    try:
        with pytest.raises(MarketHistoryError, match="busy"):
            market.lookup(PRODUCT, "size")
    finally:
        market.lookup_lock.release()
    client.send_message.assert_not_called()


def test_source_disabled_by_default_and_partial_configuration_rejected(monkeypatch):
    monkeypatch.delenv("PHONE_MARKET_REQUEST_QUEUE_URL", raising=False)
    monkeypatch.delenv("PHONE_MARKET_RESULT_QUEUE_URL", raising=False)
    assert configured_market() is None
    monkeypatch.setenv("PHONE_MARKET_REQUEST_QUEUE_URL", REQUEST_QUEUE)
    with pytest.raises(ValueError, match="both"):
        configured_market()


@pytest.mark.parametrize("urls", [("http://localhost/request", RESULT_QUEUE), (REQUEST_QUEUE, REQUEST_QUEUE),
    ("https://sqs.ca-central-1.amazonaws.com/123456789012/request?secret=yes", RESULT_QUEUE)])
def test_invalid_queue_configuration_never_sends(urls):
    with pytest.raises(ValueError):
        SqsMarketBrowser(Mock(), *urls)
