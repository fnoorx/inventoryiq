from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import subprocess
import sys

import pytest

from services.stockx_market_history import (
    MarketHistoryError, MarketSale, MarketSnapshot,
    get_product_market_data, get_size_market_data,
)


PRODUCT = "11111111-1111-4111-8111-111111111111"
VARIANT = "22222222-2222-4222-8222-222222222222"
OTHER = "33333333-3333-4333-8333-333333333333"
ZONE = "America/Toronto"
IMAGE = "https://images.stockx.com/images/Synthetic-Product.jpg?w=480"


def sale(sale_id, price="100.00", when="2026-09-15T12:00:00Z", variant=VARIANT):
    return MarketSale(sale_id, PRODUCT, variant, datetime.fromisoformat(when), Decimal(price), "CAD")


def snapshot(**changes):
    data = MarketSnapshot(
        PRODUCT, "CAD", datetime.fromisoformat("2026-09-01T00:00:00-04:00"),
        datetime.fromisoformat("2026-11-01T00:00:00-04:00"),
        datetime.fromisoformat("2026-11-02T00:00:00Z"), True,
        (sale("A"), sale("B", "110.01", variant=OTHER)), image_url=IMAGE, viewer_context="SELLER",
    )
    return replace(data, **changes)


def read(data, size=None, **kwargs):
    return get_product_market_data(PRODUCT, size, timezone=ZONE, source=lambda **_: data, **kwargs)


def test_product_summary_combines_physical_sales_not_unweighted_size_averages():
    data = snapshot(sales=(sale("A", "100.00"), sale("B", "100.00"), sale("C", "130.00", variant=OTHER)))
    result = read(data)
    assert result["scope"] == "product" and result["size"] is None
    assert result["sales_count"] == 3 and result["average_sale_price"] == Decimal("110.00")
    assert result["image_url"] == IMAGE and result["currency"] == "CAD"
    assert result["viewer_context"] == "SELLER"
    assert result["window_start"] == data.window_start.isoformat()
    assert result["fetched_at"] == data.fetched_at.isoformat()
    assert result["monthly_sales"][0]["sales_count"] == 3
    assert result["monthly_sales"][1] == {
        "month": "2026-10", "complete": True, "sales_count": 0, "average_sale_price": None,
        "observed_sales_count": 0, "observed_average_sale_price": None,
    }


def test_supplied_size_routes_to_size_helper_and_source_without_all_sizes_fallback():
    calls = []
    data = snapshot(size="US M 10.0", variant_id=VARIANT, sales=(sale("A"),))
    def source(**kwargs):
        calls.append(kwargs)
        return data
    result = get_product_market_data(PRODUCT, "10", timezone=ZONE, source=source)
    assert calls == [{"product_id": PRODUCT, "size": "10", "currency": "CAD", "viewer_context": "SELLER"}]
    assert result["scope"] == "size" and result["size"] == "10" and result["variant_id"] == VARIANT
    assert result["sales_count"] == 1
    assert get_size_market_data(PRODUCT, "10", timezone=ZONE, source=source) == result


def test_no_size_requests_product_scope():
    calls = []
    def source(**kwargs):
        calls.append(kwargs)
        return snapshot()
    get_product_market_data(PRODUCT, timezone=ZONE, source=source)
    assert calls == [{"product_id": PRODUCT, "size": None, "currency": "CAD", "viewer_context": "SELLER"}]


@pytest.mark.parametrize("size", ["", "  ", False, 10])
def test_explicit_invalid_size_never_becomes_product_lookup(size):
    with pytest.raises(MarketHistoryError, match="size"):
        get_product_market_data(PRODUCT, size, timezone=ZONE, source=lambda **_: pytest.fail("must not read"))


def test_size_helper_requires_size():
    with pytest.raises(MarketHistoryError):
        get_size_market_data(PRODUCT, None, timezone=ZONE)


@pytest.mark.parametrize("context", [None, "", "BUYER", "seller"])
@pytest.mark.parametrize("size", [None, "10"])
def test_both_helpers_reject_buyer_or_unverified_view(context, size):
    data = snapshot(viewer_context=context, size=size,
                    variant_id=VARIANT if size is not None else None, sales=(sale("A"),))
    with pytest.raises(MarketHistoryError, match="Seller View"):
        read(data, size=size)


@pytest.mark.parametrize("returned_size", ["10W", "10Y", "EU 10", "11"])
def test_other_sizes_and_systems_are_never_silently_substituted(returned_size):
    with pytest.raises(MarketHistoryError, match="size"):
        read(snapshot(size=returned_size, variant_id=VARIANT, sales=(sale("A"),)), size="10")


def test_size_lookup_rejects_product_history_and_sales_from_another_variant():
    with pytest.raises(MarketHistoryError, match="size"):
        read(snapshot(), size="10")
    with pytest.raises(MarketHistoryError, match="different variant"):
        read(snapshot(size="10", variant_id=VARIANT), size="10")
    with pytest.raises(MarketHistoryError, match="whole product"):
        read(snapshot(size="10", variant_id=VARIANT))


def test_calendar_month_uses_explicit_zone_not_timestamp_text():
    data = snapshot(sales=(sale("A", when="2026-10-01T03:59:59Z"), sale("B", "120.00", when="2026-10-01T04:00:00Z")))
    result = read(data)
    assert [(month["month"], month["sales_count"]) for month in result["monthly_sales"]] == [("2026-09", 1), ("2026-10", 1)]
    assert result["sales"][0]["sale_id"] == "B"


def test_dst_month_has_calendar_boundaries_not_fixed_thirty_days():
    data = snapshot(
        window_start=datetime.fromisoformat("2026-10-01T00:00:00-04:00"),
        window_end=datetime.fromisoformat("2026-12-01T00:00:00-05:00"),
        fetched_at=datetime.fromisoformat("2026-12-02T00:00:00Z"),
        sales=(sale("A", when="2026-11-01T03:59:59Z"), sale("B", when="2026-11-30T23:30:00-05:00")),
    )
    result = read(data)
    assert [(month["month"], month["sales_count"]) for month in result["monthly_sales"]] == [("2026-10", 1), ("2026-11", 1)]


def test_partial_history_never_claims_monthly_totals_or_complete_average():
    result = read(snapshot(complete=False))
    assert result["status"] == "partial" and result["sales_count"] is None and result["average_sale_price"] is None
    assert result["observed_sales_count"] == 2
    assert result["observed_average_sale_price"] == Decimal("105.01")
    assert all(month["sales_count"] is None and not month["complete"] for month in result["monthly_sales"])


def test_last_90_days_uses_fetch_time_and_only_verified_sales():
    data = snapshot(complete=False, window_start=datetime.fromisoformat("2026-08-01T00:00:00Z"),
                    sales=(sale("before", "90.00", when="2026-08-03T23:59:59Z"),
                           sale("boundary", "100.00", when="2026-08-04T00:00:00Z"),
                           sale("recent", "120.01", when="2026-10-01T00:00:00Z")))
    recent = read(data)["last_90_days"]
    assert recent == {
        "window_start": "2026-08-04T00:00:00+00:00", "window_end": "2026-11-02T00:00:00+00:00",
        "complete": False, "sales_count": None, "average_sale_price": None,
        "observed_sales_count": 2, "observed_average_sale_price": Decimal("110.01"),
    }
    assert read(replace(data, sales=(data.sales[0],)))["last_90_days"]["observed_average_sale_price"] is None


def test_last_90_days_is_exact_only_when_complete_window_covers_all_90_days():
    data = snapshot(window_start=datetime.fromisoformat("2026-08-01T00:00:00Z"),
                    window_end=datetime.fromisoformat("2026-11-02T00:00:00Z"))
    recent = read(data)["last_90_days"]
    assert recent["complete"] is True
    assert recent["sales_count"] == recent["observed_sales_count"] == 2
    assert recent["average_sale_price"] == recent["observed_average_sale_price"] == Decimal("105.01")
    assert read(replace(data, window_end=datetime.fromisoformat("2026-11-01T00:00:00Z")))["last_90_days"]["complete"] is False


def test_complete_window_does_not_mean_partial_calendar_month_is_complete():
    result = read(snapshot(window_start=datetime.fromisoformat("2026-09-10T00:00:00-04:00")))
    assert result["sales_count"] == 2
    assert result["monthly_sales"][0]["sales_count"] is None
    assert result["monthly_sales"][1]["sales_count"] == 0


def test_missing_source_and_blocked_lookup_have_unknown_counts_not_zero():
    for result in (get_product_market_data(PRODUCT, timezone=ZONE), read(None), read(None, size="10")):
        assert result["status"] == "unavailable"
        assert result["sales_count"] is result["average_sale_price"] is result["observed_sales_count"] is None
        assert result["monthly_sales"] == result["sales"] == []


def test_empty_complete_history_has_zero_sales_and_no_price():
    result = read(snapshot(sales=()))
    assert result["sales_count"] == 0 and result["average_sale_price"] is None
    assert result["monthly_sales"][0]["sales_count"] == 0


def test_repeated_pages_deduplicate_by_sale_id_only():
    first = sale("A")
    result = read(snapshot(sales=(first, first, replace(first, sale_id="B"))))
    assert result["sales_count"] == 2  # Identical amounts/timestamps can be separate real sales.
    with pytest.raises(MarketHistoryError, match="conflicting"):
        read(snapshot(sales=(first, replace(first, price=Decimal("101.00")))))


@pytest.mark.parametrize("changes", [
    {"price": None}, {"price": 100.0}, {"price": Decimal("NaN")}, {"price": Decimal("Infinity")},
    {"price": Decimal("0")}, {"price": Decimal("-1")}, {"price": Decimal("1.001")},
    {"currency": "USD"}, {"product_id": OTHER}, {"variant_id": "../listing"}, {"sale_id": ""},
    {"sold_at": datetime(2026, 9, 15)}, {"sold_at": datetime.fromisoformat("2026-11-01T00:00:00-04:00")},
])
def test_uncertain_or_invalid_sales_stop_the_summary_instead_of_changing_denominator(changes):
    with pytest.raises(MarketHistoryError):
        read(snapshot(sales=(replace(sale("A"), **changes),)))


@pytest.mark.parametrize("changes", [
    {"product_id": OTHER}, {"currency": "USD"}, {"complete": "true"},
    {"window_start": datetime(2026, 9, 1)},
    {"window_end": datetime.fromisoformat("2026-08-01T00:00:00Z")},
    {"fetched_at": datetime.fromisoformat("2026-10-01T00:00:00Z")},
    {"window_start": datetime.fromisoformat("2000-01-01T00:00:00Z")},
])
def test_invalid_snapshot_identity_coverage_and_windows_are_rejected(changes):
    with pytest.raises(MarketHistoryError):
        read(snapshot(**changes))


@pytest.mark.parametrize("image", [
    "http://images.stockx.com/images/test.jpg", "https://other.test/image.jpg",
    "https://images.stockx.com.evil.test/images/test.jpg", "https://user@images.stockx.com/images/test.jpg",
    "https://images.stockx.com:443/images/test.jpg", "javascript:alert(1)", 123,
])
def test_images_must_be_observed_stockx_cdn_urls(image):
    with pytest.raises(MarketHistoryError, match="image"):
        read(snapshot(image_url=image))


@pytest.mark.parametrize("kwargs", [
    {"product_id": "../selling/listings"}, {"timezone": "Unknown/Zone"}, {"timezone": None}, {"currency": "USD"},
])
def test_invalid_requests_stop_before_source_access(kwargs):
    params = {"product_id": PRODUCT, "timezone": ZONE, "source": lambda **_: pytest.fail("must not read")}
    params.update(kwargs)
    with pytest.raises(MarketHistoryError):
        get_product_market_data(**params)


def test_source_errors_do_not_expose_provider_tokens_or_response_bodies():
    def source(**kwargs):
        raise RuntimeError("synthetic-private-token")
    with pytest.raises(MarketHistoryError) as error:
        get_product_market_data(PRODUCT, timezone=ZONE, source=source)
    assert "synthetic-private-token" not in str(error.value)
    assert error.value.__suppress_context__


def test_import_is_independent_of_bot_auth_sheets_and_database():
    code = (
        "import sys; import services.stockx_market_history; "
        "assert not {'services.stockx', 'services.stockx_selling', 'services.sheets', "
        "'services.inventory_repository', 'utils.stockx_api'} & set(sys.modules)"
    )
    subprocess.run([sys.executable, "-c", code], check=True, capture_output=True, text=True)


def test_partial_history_lists_months_without_sales_between_observed_sales():
    data = snapshot(complete=False, window_start=datetime.fromisoformat("2026-07-10T12:00:00Z"),
                    window_end=datetime.fromisoformat("2026-11-02T00:00:00Z"),
                    sales=(sale("old", "90.00", when="2026-07-10T12:00:00Z"),
                           sale("new", "120.00", when="2026-11-01T12:00:00Z")))
    months = read(data)["monthly_sales"]
    assert [(m["month"], m["observed_sales_count"], m["observed_average_sale_price"]) for m in months] == [
        ("2026-07", 1, Decimal("90.00")), ("2026-08", 0, None), ("2026-09", 0, None),
        ("2026-10", 0, None), ("2026-11", 1, Decimal("120.00"))]
