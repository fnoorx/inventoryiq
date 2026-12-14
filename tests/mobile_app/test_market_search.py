from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock
import time

import pytest
import requests

from mobile_app.catalog import CatalogError
from mobile_app.market_search import StockxStyleCatalog, StockxStyleMarketSearch
from services.stockx_market_history import MarketHistoryError


PRODUCT = "11111111-1111-4111-8111-111111111111"
VARIANT = "22222222-2222-4222-8222-222222222222"
OTHER = "33333333-3333-4333-8333-333333333333"


def adapter(*, variants=None, details=None, candidates=None, **kwargs):
    def read(path, params=None):
        if path == "/catalog/search":
            assert params == {"query": "ZZ0002-910", "pageNumber": 1, "pageSize": 5}
            return {"products": candidates if candidates is not None else [
                {"productId": OTHER, "styleId": "ZZ0002-911"},
                {"productId": PRODUCT, "styleId": "ZZ0002-910/ZZ0005-910"}]}
        if path.endswith("/variants"):
            return variants if variants is not None else [{"variantId": VARIANT, "variantValue": "M 10.0"}]
        assert path == f"/catalog/products/{PRODUCT}"
        return details if details is not None else {"productId": PRODUCT, "title": "Test shoe",
            "styleId": "ZZ0002-910/ZZ0005-910", "urlKey": "test-shoe", "productType": "sneakers"}
    return StockxStyleMarketSearch(read_json=Mock(side_effect=read), **kwargs)


def test_exact_style_uses_existing_matching_and_whole_product_scope():
    market = SimpleNamespace(lookup=Mock(return_value={"status": "partial"}))
    search = adapter(seller_market=market)
    result = search.search(" zz0002-910 ")
    assert result["status"] == "matched"
    assert result["product"]["product_id"] == PRODUCT
    assert result["product"]["stockx_url"] == "https://stockx.com/test-shoe"
    assert result["product"]["variant_id"] is None
    assert not any(call.args[0].endswith("/variants") for call in search.read_json.call_args_list)
    assert market.lookup.call_args.args[1] == "product"


def test_catalog_only_lists_exact_sizes_without_seller_browser_or_live_prices():
    market = SimpleNamespace(lookup=Mock())
    prices = SimpleNamespace(read=Mock())
    search = adapter(seller_market=market, live_prices=prices)
    product = search.search("ZZ0002-910", catalog_view="product")
    assert product["product"]["stockx_url"] == "https://stockx.com/test-shoe"
    assert product["product"]["product_type"] == "sneakers"
    assert not any(call.args[0].endswith("/variants") for call in search.read_json.call_args_list)
    result = search.search("ZZ0002-910", catalog_view="catalog")
    assert result["product"]["stockx_url"] == "https://stockx.com/test-shoe"
    assert result["sizes"] == [{"size": "M 10.0", "size_system": "", "variant_id": VARIANT}]
    market.lookup.assert_not_called()
    prices.read.assert_not_called()
    assert adapter(candidates=[
        {"productId": PRODUCT, "styleId": "ZZ0002-910"},
        {"productId": OTHER, "styleId": "ZZ0002-910"},
    ]).search("ZZ0002-910", catalog_view="product")["status"] == "ambiguous"


def test_unique_normalized_size_preserves_raw_variant_and_decimal_report():
    report = {"status": "partial", "sales_count": None, "observed_average_sale_price": Decimal("123.45")}
    market = SimpleNamespace(lookup=Mock(return_value=report))
    result = adapter(seller_market=market).search("ZZ0002-910", "10")
    assert result["product"]["variant_id"] == VARIANT
    assert result["product"]["variant_value"] == "M 10.0"
    assert result["market"] is report
    assert result["market"]["sales_count"] is None
    assert market.lookup.call_args.args[1] == "size"


@pytest.mark.parametrize("variants", [[], [{"variantId": VARIANT, "variantValue": "10W"}],
    [{"variantId": VARIANT, "variantValue": "10"}, {"variantId": OTHER, "variantValue": "M 10"}]])
def test_missing_or_ambiguous_size_never_falls_back_to_product(variants):
    market = SimpleNamespace(lookup=Mock())
    assert adapter(variants=variants, seller_market=market).search("ZZ0002-910", "10")["status"] == "not_found"
    market.lookup.assert_not_called()


def test_inventory_exact_id_reuses_product_and_revalidates_variant_by_stored_size():
    unit = {"inventory_id": "INV-000001", "style_code": "ZZ0002-910", "size": "10",
            "stockx_product_id": PRODUCT, "stockx_variant_id": OTHER}
    inventory = Mock(return_value=unit)
    search = adapter(inventory_lookup=inventory)
    result = search.search("inv-000001")
    inventory.assert_called_once_with("INV-000001")
    assert result["inventory_id"] == "INV-000001"
    assert result["product"]["variant_id"] == VARIANT
    assert search.read_json.call_args_list[0].args[0] == f"/catalog/products/{PRODUCT}"


@pytest.mark.parametrize("identifier,size", [("INV-ABC", None), ("INV-000000", None),
    ("INV-000001", "10"), ("", None), ("ZZ0002-910", ""), (None, None)])
def test_invalid_identity_stops_before_catalog(identifier, size):
    search = adapter()
    with pytest.raises(ValueError):
        search.search(identifier, size)
    search.read_json.assert_not_called()


@pytest.mark.parametrize("unit", [None, {"inventory_id": "INV-000002"},
    {"inventory_id": "INV-000001", "style_code": "ZZ0002-910", "size": ""}])
def test_inventory_lookup_missing_wrong_or_incomplete_stops(unit):
    search = adapter(inventory_lookup=lambda _: unit)
    with pytest.raises(ValueError):
        search.search("INV-000001")
    search.read_json.assert_not_called()


@pytest.mark.parametrize("details", [{"productId": PRODUCT, "styleId": "ZZ0002-911", "title": "Wrong"},
    {"productId": PRODUCT, "styleId": "ZZ0002-910", "title": ""}])
def test_revalidates_product_style_and_title(details):
    assert adapter(details=details).search("ZZ0002-910")["status"] == "not_found"


def test_conflicting_product_id_rejected():
    with pytest.raises(CatalogError):
        adapter(details={"productId": OTHER}).search("ZZ0002-910")


def test_optional_market_failure_keeps_verified_product_and_missing_amounts():
    market = SimpleNamespace(lookup=Mock(side_effect=MarketHistoryError("internal provider data")))
    result = adapter(seller_market=market).search("ZZ0002-910", "10")
    assert result["status"] == "matched"
    assert result["market"]["status"] == "unavailable"
    assert result["market"]["average_sale_price"] is None
    assert "internal" not in result["market"]["message"]


def test_official_prices_are_available_without_the_seller_browser():
    prices = SimpleNamespace(read=Mock(return_value={"currency": "CAD", "highest_bid": "100.00"}))
    result = adapter(live_prices=prices).search("ZZ0002-910", "10")
    prices.read.assert_called_once_with(PRODUCT, VARIANT)
    assert result["live_prices"]["highest_bid"] == "100.00"
    assert result["market"]["status"] == "unavailable"
    assert result["market"]["average_sale_price"] is None


def test_request_deadline_is_forwarded_to_seller_market():
    market = SimpleNamespace(lookup=Mock(return_value={"status": "partial"}))
    adapter(seller_market=market).search("ZZ0002-910", deadline=123.0)
    assert market.lookup.call_args.kwargs == {"deadline": 123.0}


def test_style_catalog_rejects_exhausted_deadline_before_get():
    get = Mock()
    reader = StockxStyleCatalog(get=get, headers_fn=lambda _: {})
    with pytest.raises(CatalogError, match="time limit"):
        reader.read_json("/catalog/search", {"query": "ZZ0002-910", "pageNumber": 1, "pageSize": 5},
                         deadline=time.monotonic() - 1)
    get.assert_not_called()


def test_cold_style_search_get_uses_remaining_budget():
    get = Mock(side_effect=requests.Timeout())
    reader = StockxStyleCatalog(get=get, headers_fn=lambda _: {})
    with pytest.raises(CatalogError, match="reached"):
        reader.read_json("/catalog/search", {"query": "ZZ0002-910", "pageNumber": 1, "pageSize": 5},
                         deadline=time.monotonic() + 4)
    connect, read = get.call_args.kwargs["timeout"]
    assert 0 < connect < 3 and 0 < read < 6 and connect + read < 4


def test_catalog_get_only_and_decimal_json(monkeypatch):
    monkeypatch.setattr("mobile_app.market_search.time.sleep", lambda _: None)
    response = SimpleNamespace(status_code=200, json=Mock(return_value={"products": []}))
    get = Mock(return_value=response)
    reader = StockxStyleCatalog(get=get, headers_fn=lambda _: {"Authorization": "Bearer secret"})
    assert reader.read_json("/catalog/search", {"query": "ZZ0002-910", "pageNumber": 1, "pageSize": 5}) == {"products": []}
    assert get.call_args.args[0] == "https://api.stockx.com/v2/catalog/search"
    assert get.call_args.kwargs["allow_redirects"] is False
    assert get.call_args.kwargs["timeout"] == (3, 6)
    response.json.assert_called_once_with(parse_float=Decimal)
    with pytest.raises(CatalogError):
        reader.read_json("/selling/listings")
    assert get.call_count == 1


@pytest.mark.parametrize("changed,expected", [(False, 1), (True, 2)])
def test_401_rereads_only_changed_access_token_without_refresh(monkeypatch, changed, expected):
    monkeypatch.setattr("mobile_app.market_search.time.sleep", lambda _: None)
    headers = Mock(side_effect=[{"Authorization": "Bearer old"}, {"Authorization": "Bearer new" if changed else "Bearer old"}])
    get = Mock(side_effect=[SimpleNamespace(status_code=401), SimpleNamespace(status_code=200, json=lambda **_: {})])
    reader = StockxStyleCatalog(get=get, headers_fn=headers)
    if changed:
        assert reader.read_json(f"/catalog/products/{PRODUCT}") == {}
    else:
        with pytest.raises(CatalogError, match="authorization"):
            reader.read_json(f"/catalog/products/{PRODUCT}")
    assert get.call_count == expected
