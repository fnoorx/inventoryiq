from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mobile_app import brand_scans
from services.launch.models import (
    LaunchCandidate,
    LaunchCheck,
    LaunchProduct,
    LaunchSizeMarket,
    LaunchRankingResult,
)


def launch_product(**overrides):
    values = {
        "title": "Model F Test",
        "subtitle": "Men's Shoes",
        "url": "https://www.store.example.test/releases/products/test",
        "product_id": "p1",
        "style_code": "AB1234-001",
        "price": 180.0,
        "real_price": 203.40,
        "currency": "CAD",
        "image_url": "https://static.store.example.test/test.jpg",
        "product_type": "Footwear",
        "launch_status": "AVAILABLE",
        "available_sizes": ["10", "10.5"],
        "available_size_details": [],
    }
    values.update(overrides)
    return LaunchProduct(**values)


def test_launch_rows_keep_availability_and_decimal_prices():
    calls = []

    def fetcher(*, target_sizes):
        calls.append(target_sizes)
        return [launch_product(price=Decimal("180.10"))]

    [row] = brand_scans.scan_brand_sources("launch", target_sizes=["10"], launch_fetcher=fetcher)

    assert calls == [{"10"}]
    assert row["source"] == "launch"
    assert row["style_codes"] == ["AB1234-001"]
    assert row["listed_price_cad"] == Decimal("180.10")
    assert row["checkout_price_cad"] == Decimal("203.40")
    assert row["available_sizes"] == ["10", "10.5"]
    assert row["category"] == "footwear"
    assert row["change_type"] is None


def test_launch_missing_or_non_cad_prices_remain_unknown():
    [row] = brand_scans.scan_brand_sources(
        "launch",
        launch_fetcher=lambda **kwargs: [launch_product(price=None, real_price=None, currency="USD")],
    )
    assert row["listed_price_cad"] is None
    assert row["checkout_price_cad"] is None


def test_launch_bids_use_exact_available_sizes_cad_fees_and_budget(monkeypatch):
    from services.launch import pricing
    from mobile_app.launch_budget import rank_launch_result

    monkeypatch.setattr(pricing, "DISCOUNT_RATE", 0.8)
    monkeypatch.setattr(pricing, "TAX_RATE", 1.13)
    product = launch_product(price=Decimal("100.00"), available_sizes=["10", "10.5", "11"])
    catalog = SimpleNamespace(
        search=Mock(return_value={"status": "matched", "product": {"product_id": "stockx-id"}}),
        catalog_sizes=Mock(return_value={"sizes": [
            {"size": "M 10", "variant_id": "a"}, {"size": "10.5", "variant_id": "b"},
            {"size": "11W", "variant_id": "wrong-size"}, {"size": "12", "variant_id": "out-of-stock"},
        ]}),
    )
    live_prices = SimpleNamespace(read=Mock(side_effect=[
        {"currency": "CAD", "highest_bid": "85.00"}, {"currency": "CAD", "highest_bid": "200.00"},
    ]))
    result = brand_scans.scan_launch_bids(catalog, live_prices, fetcher=lambda **_: [product])
    [row] = result["candidates"]
    assert row["size"] == "10.5"
    assert row["checkout_price_cad"] == "90.40"
    assert row["seller_payout_cad"] == Decimal("172.00")
    assert row["profit_cad"] == "81.60"
    assert row["highlight_reason"] == "highest bid"
    assert result["excluded_count"] == 1
    assert [call.args[1] for call in live_prices.read.call_args_list] == ["a", "b"]
    assert rank_launch_result(result, "90.39")["candidates"] == []
    assert rank_launch_result(result, "90.40")["total_profit_cad"] == "81.60"


def test_catalogue_reuses_category_filter_and_preserves_nullable_price():
    rows = [
        {"product": "Running Shoe", "link": "https://brand/shoe", "style_codes": ["ab1234-001"],
         "price": "$129.99 CAD", "image_url": "img", "category": "footwear"},
        {"product": "Hoodie", "link": "https://brand/top", "style_codes": ["cd1234-001"],
         "price": "N/A", "image_url": "", "category": "apparel"},
        {"product": "Bag", "link": "https://brand/bag", "style_codes": ["ef1234-001"],
         "price": "$45", "category": "other"},
    ]
    [row] = brand_scans.scan_brand_sources(
        "brand_catalogue", category="FOOTWEAR", catalogue_fetcher=lambda category: rows
    )
    assert row == {
        "source": "brand_catalogue",
        "name": "Running Shoe",
        "style_codes": ["AB1234-001"],
        "listed_price_cad": Decimal("129.99"),
        "url": "https://brand/shoe",
        "image_url": "img",
        "category": "footwear",
        "change_type": None,
    }


def test_catalogue_blank_category_keeps_both_supported_categories():
    rows = [
        {"product": "Hoodie", "style_codes": [], "price": "N/A", "category": "apparel"},
        {"product": "Bottle", "style_codes": [], "price": "$20", "category": "other"},
    ]
    result = brand_scans.scan_brand_sources(
        "brand_catalogue", catalogue_fetcher=lambda category: rows
    )
    assert len(result) == 1
    assert result[0]["category"] == "apparel"
    assert result[0]["listed_price_cad"] is None


def test_unknown_source_and_category_are_rejected():
    with pytest.raises(ValueError, match="Source"):
        brand_scans.scan_brand_sources("brand")
    with pytest.raises(ValueError, match="Category"):
        brand_scans.scan_brand_sources("brand_catalogue", category="bags", catalogue_fetcher=lambda _: [])


def test_launch_presenter_reuses_profit_filter_and_roi_ranking_without_fetching():
    product = launch_product(price=180.0, real_price=200.0)
    losing_size = LaunchSizeMarket(
        size="9", market_data=None, avg_sales=None, net_sales=None,
        highest_bid=None, net_highest_bid=None, avg_sale_profit=None,
        highest_bid_profit=None, profit=None, profit_source=None,
        net_sales_above_real_price=False, net_highest_bid_above_real_price=False,
        worth_highlighting=False,
    )
    profitable_size = LaunchSizeMarket(
        size="10", market_data=None, avg_sales=300.0, net_sales=270.0,
        highest_bid=250.0, net_highest_bid=225.0, avg_sale_profit=70.0,
        highest_bid_profit=25.0, profit=70.0, profit_source="avg sale",
        net_sales_above_real_price=True, net_highest_bid_above_real_price=True,
        worth_highlighting=True,
    )
    check = LaunchCheck(
        product=product, market_data=None, size_checks=[losing_size, profitable_size],
        best_size="10", best_sale=300.0, best_net_sale=270.0, best_bid=250.0,
        best_net_bid=225.0, best_profit_source="avg sale", estimated_profit=70.0,
        worth_buying=True,
    )

    output = brand_scans.present_launch_results([check])

    assert output["ranking_mode"] == "roi"
    assert output["total_listed_price_cad"] == "200.00"
    [candidate] = output["candidates"]
    assert candidate["size"] == "10"
    assert candidate["seller_payout_cad"] == "270.00"
    assert candidate["profit_cad"] == "70.00"
    assert candidate["roi"] == "0.35"
    assert candidate["highlight"] is True


def test_launch_budget_presentation_uses_existing_knapsack_and_nullable_money():
    product = launch_product(real_price=None)
    size_check = LaunchSizeMarket(
        size="10", market_data=None, avg_sales=None, net_sales=None,
        highest_bid=None, net_highest_bid=None, avg_sale_profit=None,
        highest_bid_profit=None, profit=None, profit_source=None,
        net_sales_above_real_price=False, net_highest_bid_above_real_price=False,
        worth_highlighting=False,
    )
    candidate = LaunchCandidate(product=product, size_check=size_check, roi=None)
    ranking = LaunchRankingResult(
        mode="budget", budget=100, candidates=[candidate], total_real_price=0, total_profit=0
    )
    # Use a simple existing check with no profitable sizes: no synthetic cost is invented.
    check = LaunchCheck(product, None, [size_check], None, None, None, None, None, None, None, False)
    output = brand_scans.present_launch_results([check], budget=100)
    assert output["ranking_mode"] == "budget"
    assert output["budget_cad"] == "100.00"
    assert output["candidates"] == []
    assert ranking.candidates[0].product.real_price is None


def test_brand_catalogue_presenter_keeps_only_existing_candidates_and_nullable_fields():
    from services.catalogue_profitability import CatalogueCheckResult, CatalogueProfitCandidate
    from services.brand_catalogue import BrandCatalogueScan

    candidate = CatalogueProfitCandidate(
        product="Basic Test", link="https://brand/test", style_code="AA1234-001",
        listed_price=100.0, discounted_price=113.0, best_size="10",
        avg_sale=None, net_avg_sale=None, highest_bid=200.0,
        net_highest_bid=180.0, estimated_profit=67.0, profit_source="highest bid",
        stockx_link="https://stockx/test",
    )
    result = CatalogueCheckResult(
        discount_percent=0.0, scanned_style_codes=4,
        skipped_missing_price=1, unresolved_style_codes=["BB1234-001"],
        stockx_error_style_codes=[], candidates=[candidate],
    )
    scan = BrandCatalogueScan(
        category="footwear",
        products=[{"product": "Basic Test", "link": "https://brand/test", "category": "footwear", "image_url": "img"}],
        result=result,
    )

    output = brand_scans.present_brand_catalogue_scan(scan)

    assert output["scanned_style_codes"] == 4
    assert output["unresolved_style_codes"] == ["BB1234-001"]
    [row] = output["candidates"]
    assert row["listed_price_cad"] == "100.00"
    assert row["seller_payout_cad"] == "180.00"
    assert row["market_average_cad"] is None
    assert row["profit_cad"] == "67.00"
    assert row["category"] == "footwear"
    assert row["stockx_url"] == "https://stockx/test"
