"""Copy-mode market prices use a fixed GET and never instantiate the selling reader."""
from types import SimpleNamespace

import pytest

from mobile_app.live_prices import CopiedStockxLivePrices, StockxLivePrices


PRODUCT = "11111111-1111-4111-8111-111111111111"
VARIANT = "22222222-2222-4222-8222-222222222222"


def test_market_read_is_get_only_bounded_and_cached(monkeypatch):
    import services.stockx_selling as selling
    monkeypatch.setattr(selling.StockxSellingReader, "__init__", lambda *args, **kwargs: pytest.fail("writer constructed"))
    calls = []
    def get(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(status_code=200, json=lambda: {
            "currencyCode": "CAD", "standardMarketData": {"lowestAsk": "123.45"},
            "flexMarketData": {"lowestAsk": "120", "beatUS": "bad"}, "highestBidAmount": "99"})
    reader = CopiedStockxLivePrices(headers=lambda: {"Authorization": "Bearer synthetic"}, get=get)
    result = reader.read(PRODUCT, VARIANT)
    assert result == {"currency": "CAD", "lowest_ask": "123.45", "highest_bid": "99.00",
                      "flex_lowest_ask": "120.00", "beat_us": None}
    assert reader.read(PRODUCT, VARIANT) == result and len(calls) == 1
    assert calls[0][0] == f"https://api.stockx.com/v2/catalog/products/{PRODUCT}/variants/{VARIANT}/market-data"
    assert calls[0][1]["params"] == {"currencyCode": "CAD"}
    assert calls[0][1]["timeout"] == (3, 6) and calls[0][1]["allow_redirects"] is False
    with pytest.raises(ValueError):
        reader.read("../invalid", VARIANT)
    assert len(calls) == 1


@pytest.mark.parametrize("changed, expected", [(False, 1), (True, 2)])
def test_unauthorized_only_retries_after_rereading_a_changed_access_token(changed, expected):
    reads, calls = [], []
    def headers():
        reads.append(1)
        token = "new" if changed and len(reads) > 1 else "old"
        return {"Authorization": "Bearer " + token}
    def get(url, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return SimpleNamespace(status_code=401)
        return SimpleNamespace(status_code=200, json=lambda: {"currencyCode": "CAD"})
    reader = CopiedStockxLivePrices(headers=headers, get=get)
    if changed:
        assert reader.read(PRODUCT, VARIANT)["lowest_ask"] is None
    else:
        with pytest.raises(ValueError, match="unavailable"):
            reader.read(PRODUCT, VARIANT)
    assert len(calls) == expected and len(reads) == 2


def test_wrong_currency_is_not_presented_as_cad():
    reader = CopiedStockxLivePrices(headers=lambda: {}, get=lambda *a, **k: SimpleNamespace(
        status_code=200, json=lambda: {"currencyCode": "USD", "highestBidAmount": "100"}))
    with pytest.raises(ValueError, match="CAD"):
        reader.read(PRODUCT, VARIANT)


def test_business_live_prices_read_top_level_cad_quotes_and_reject_conflicting_identity():
    payload = {"currencyCode": "CAD", "productId": PRODUCT, "variantId": VARIANT,
               "lowestAskAmount": "150.00", "highestBidAmount": "140.00", "flexLowestAskAmount": "147.00"}
    get = lambda *args, **kwargs: SimpleNamespace(status_code=200, json=lambda: payload)
    reader = StockxLivePrices(headers=lambda: {}, get=get)
    assert reader.read(PRODUCT, VARIANT) == {"currency": "CAD", "lowest_ask": "150.00", "highest_bid": "140.00",
                                            "flex_lowest_ask": "147.00", "beat_us": None}
    with pytest.raises(ValueError, match="product and size"):
        reader.read(PRODUCT, PRODUCT)
