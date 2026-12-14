from decimal import Decimal

import pytest

from services.stockx_selling import (
    StockxBudgetExceeded,
    StockxReadError,
    StockxSellingReader,
    parse_listing,
    parse_market_data,
    parse_payout,
)


class FakeResponse:
    def __init__(self, status_code=200, data=None, text=""):
        self.status_code = status_code
        self._data = data
        self.text = text

    def json(self):
        if self._data is None:
            raise ValueError("no JSON")
        return self._data


class FakeStockx:
    """Answers GET requests by path; records every call."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def get(self, url, headers=None, params=None, **kwargs):
        path = url.split("/v2", 1)[1]
        self.calls.append((path, dict(params or {})))
        response = self.responses[path]
        if isinstance(response, list):
            return response[(params or {}).get("pageNumber", 1) - 1]
        return response


def listing(listing_id="L1", amount="185", inventory_type="STANDARD", variant_id="V1"):
    return {
        "listingId": listing_id,
        "status": "ACTIVE",
        "amount": amount,
        "currencyCode": "CAD",
        "inventoryType": inventory_type,
        "product": {"productId": "P1", "productName": "Test Trainer", "styleId": "zz0006-904"},
        "variant": {"variantId": variant_id, "variantValue": "8"},
    }


def reader(fake, max_requests=100):
    return StockxSellingReader(max_requests=max_requests, get=fake.get, headers=lambda: {})


def test_active_listings_reads_every_page():
    fake = FakeStockx(
        {
            "/selling/listings": [
                FakeResponse(data={"listings": [listing("L1")], "hasNextPage": True}),
                FakeResponse(data={"listings": [listing("L2")], "hasNextPage": False}),
            ]
        }
    )

    listings = reader(fake).active_listings()

    assert [item.listing_id for item in listings] == ["L1", "L2"]
    assert [params["pageNumber"] for _, params in fake.calls] == [1, 2]
    assert fake.calls[0][1]["listingStatuses"] == "ACTIVE"


def test_a_failed_page_fails_the_whole_read_instead_of_returning_part():
    fake = FakeStockx(
        {
            "/selling/listings": [
                FakeResponse(data={"listings": [listing("L1")], "hasNextPage": True}),
                FakeResponse(status_code=500, text="server error"),
            ]
        }
    )

    with pytest.raises(StockxReadError, match="returned 500"):
        reader(fake).active_listings()


def test_listing_fields_are_parsed_as_exact_money():
    parsed = parse_listing(listing(amount="185.5"))

    assert parsed.amount == Decimal("185.50")
    assert (parsed.style_code, parsed.size, parsed.inventory_type) == ("ZZ0006-904", "8", "STANDARD")
    assert parsed.problems == ()


def test_missing_listing_fields_are_reported_not_guessed():
    item = listing(amount=None)
    del item["inventoryType"]
    item["variant"] = {}

    parsed = parse_listing(item)

    assert parsed.amount is None
    assert set(parsed.problems) == {
        "missing inventoryType",
        "missing variantId",
        "missing or unreadable amount",
    }


def test_payout_adjustments_are_parsed():
    payout = parse_payout(
        {
            "totalPayout": "158.65",
            "salePrice": "185",
            "totalAdjustments": "-26.35",
            "currencyCode": "cad",
            "adjustments": [
                {"adjustmentType": "Transaction Fee", "amount": "-14.80", "percentage": "0.08"},
                {"adjustmentType": "Payment Processing", "amount": "-5.55", "percentage": "0.03"},
                {"adjustmentType": "Shipping", "amount": "-6.00", "percentage": None},
            ],
        }
    )

    assert payout.total_payout == Decimal("158.65")
    assert payout.currency_code == "CAD"
    assert [item.percentage for item in payout.adjustments] == [Decimal("0.08"), Decimal("0.03"), None]
    assert payout.adjustments[2].amount == Decimal("-6.00")


@pytest.mark.parametrize("payout", [None, "n/a", []])
def test_missing_payout_object_is_none(payout):
    assert parse_payout(payout) is None


def test_market_data_is_fetched_once_per_variant_and_blocks_follow_inventory_type():
    path = "/catalog/products/P1/variants/V1/market-data"
    fake = FakeStockx(
        {
            path: FakeResponse(
                data={
                    "standardMarketData": {"beatUS": "179", "lowestAsk": "180"},
                    "flexMarketData": {"beatUS": "170", "lowestAsk": None},
                    "directMarketData": {"beatUS": "1"},
                }
            )
        }
    )
    stockx = reader(fake)

    first = stockx.market_data("P1", "V1")
    second = stockx.market_data("P1", "V1")

    assert first is second
    assert fake.calls == [(path, {"currencyCode": "CAD"})]
    assert first.block_for("STANDARD").beat_us == Decimal("179.00")
    assert first.block_for("FLEX").lowest_ask is None
    assert first.block_for("DIRECT") is None
    assert first.currency_code == "CAD"


@pytest.mark.parametrize("value", ["abc", "NaN", "Infinity", "", True])
def test_unreadable_market_values_become_none(value):
    data = parse_market_data({"standardMarketData": {"beatUS": value}}, "P1", "V1")
    assert data.standard.beat_us is None


def test_the_highest_bid_is_read_and_null_means_no_bids():
    assert parse_market_data({"highestBidAmount": "142.5"}, "P1", "V1").highest_bid == Decimal("142.50")
    assert parse_market_data({"highestBidAmount": None}, "P1", "V1").highest_bid is None


def test_an_explicit_other_currency_is_kept_for_the_repricer_to_hold_on():
    assert parse_market_data({"currencyCode": "usd"}, "P1", "V1").currency_code == "USD"


def test_the_request_budget_is_enforced_before_calling_stockx():
    fake = FakeStockx({"/selling/listings/L1": FakeResponse(data={"payout": None})})
    stockx = reader(fake, max_requests=1)

    stockx.listing_payout("L1")
    with pytest.raises(StockxBudgetExceeded):
        stockx.listing_payout("L1")

    assert len(fake.calls) == 1 and stockx.requests_made == 1


def test_non_json_and_non_object_responses_are_read_errors():
    fake = FakeStockx(
        {
            "/selling/listings/L1": FakeResponse(data=None),
            "/selling/listings/L2": FakeResponse(data=[1, 2]),
        }
    )
    stockx = reader(fake)

    with pytest.raises(StockxReadError, match="did not return JSON"):
        stockx.listing_payout("L1")
    with pytest.raises(StockxReadError, match="unexpected shape"):
        stockx.listing_payout("L2")


def test_an_unreadable_highest_bid_is_not_the_same_as_no_bids():
    none = parse_market_data({"highestBidAmount": None}, "P1", "V1")
    unreadable = parse_market_data({"highestBidAmount": "unreadable"}, "P1", "V1")

    assert (none.highest_bid, none.highest_bid_unreadable) == (None, False)
    assert (unreadable.highest_bid, unreadable.highest_bid_unreadable) == (None, True)


def test_retries_count_toward_the_budget_and_network_failures_are_read_errors():
    import requests
    from types import SimpleNamespace
    from services.stockx_selling import StockxReadError, StockxSellingReader

    retried = SimpleNamespace(status_code=200, text="", json=lambda: {"listings": []}, stockx_attempts=3)
    reader = StockxSellingReader(max_requests=10, get=lambda *a, **k: retried, headers=dict)
    reader.listing("L1")
    assert reader.requests_made == 3

    def timeout(*args, **kwargs):
        error = requests.ConnectionError("timed out")
        error.stockx_attempts = 3
        raise error

    failing = StockxSellingReader(max_requests=10, get=timeout, headers=dict)
    with pytest.raises(StockxReadError, match="ConnectionError: timed out"):
        failing.listing("L1")
    assert failing.requests_made == 3


def test_the_reader_passes_its_remaining_budget_to_each_request():
    from types import SimpleNamespace
    from services.stockx_selling import StockxSellingReader

    limits = []

    def get(url, headers=None, params=None, max_attempts=None):
        limits.append(max_attempts)
        return SimpleNamespace(status_code=200, text="", json=lambda: {}, stockx_attempts=1)

    reader = StockxSellingReader(max_requests=3, get=get, headers=dict)
    reader.listing("L1")
    reader.listing("L2")

    assert limits == [3, 2]
