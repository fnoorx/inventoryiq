import html
import json

import pytest

from services import launch
from services.launch import market, brand
from services.launch.models import LaunchCandidate, LaunchProduct, LaunchSizeMarket


def brand_page(state: dict) -> str:
    next_data = {"props": {"pageProps": {"initialState": json.dumps(state)}}}
    return f'<html><script id="__NEXT_DATA__" type="application/json">{html.escape(json.dumps(next_data))}</script></html>'


STATE = {"product": {
    "threads": {"data": {"items": {"t1": {"seo": {"slug": "sample-trainer-black-zz0009-906"}, "productIds": ["p1", "p2"]}}}},
    "products": {"data": {"items": {
        "p1": {"title": "Sample Trainer Black", "styleColor": "ZZ0009-906", "currentPrice": 250, "currency": "CAD",
               "productType": "FOOTWEAR", "launchStatus": "ACTIVE",
               "skus": [{"brand_size": "11", "available": True, "id": "sku11", "gtin": "000015", "level": "LOW",
                         "country_specifications": [{"localized_size": "11"}]},
                        {"brand_size": "12", "available": True}]},
        "p2": {"title": "Sample Trainer Youth", "styleColor": "ZZ0033-906", "currentPrice": 180},
    }}},
    "availabilities": {"data": {"items": {
        "p1": {"sizes": {"10.5": {"available": True, "skuId": "sku105", "gtin": "000014"}, "11.5": {"available": False}}},
        "p2": {"sizes": {"5Y": {"available": True}}},
    }}},
}}


def test_brand_state_is_parsed_into_target_size_products():
    state = brand.extract_initial_state(brand_page(STATE))
    [product] = brand.parse_products(state, target_sizes={"10.5", "11", "11.5"})

    assert (product.title, product.style_code, product.price, product.real_price, product.url) == (
        "Sample Trainer Black", "ZZ0009-906", 250.0, 169.5,
        "https://www.store.example.test/releases/products/sample-trainer-black-zz0009-906",
    )
    assert product.available_sizes == ["10.5", "11"]
    assert product.available_size_details[1] == {
        "size": "11", "localized_size": "11", "sku_id": "sku11", "gtin": "000015", "stock_level": "LOW", "available": True,
    }
    with pytest.raises(ValueError, match="__NEXT_DATA__ payload was not found"):
        brand.extract_initial_state("<html></html>")


def test_product_urls_come_from_the_in_stock_index(monkeypatch):
    monkeypatch.setattr(brand, "fetch_html", lambda url: brand_page(STATE))
    assert brand.fetch_launch_product_urls() == ["https://www.store.example.test/releases/products/sample-trainer-black-zz0009-906"]


def product(real_price=169.5, sizes=("10.5", "11"), style="ZZ0009-906"):
    return LaunchProduct("Sample Trainer", None, "u", "p1", style, 250.0, real_price, "CAD", None, None, None, list(sizes), [])


def test_evaluate_product_uses_net_sale_after_11_percent_fees():
    check = market.evaluate_product(
        product(), {"M 10.5": {"avg_sales": 260, "highest_bid": 230}, "11": {"avg_sales": 300, "highest_bid": 320}}
    )
    first, second = check.size_checks
    assert (first.net_sales, first.avg_sale_profit, first.highest_bid_profit, first.worth_highlighting) == (
        231.4, 61.9, 35.2, True,
    )
    assert (second.profit, second.profit_source) == (115.3, "highest bid")
    assert (check.best_size, check.estimated_profit, check.worth_buying) == ("11", 115.3, True)
    assert market.evaluate_product(product(), None).estimated_profit is None
    assert market.market_for_size({"10.5.0": 1}, "10.5") == 1
    assert market.best_profit_result(None, None) == (None, None)


def test_market_lookups_are_made_once_per_style(monkeypatch):
    calls = []
    monkeypatch.setattr(market, "get_productId", lambda style: calls.append(style) or f"id-{style}")
    monkeypatch.setattr(market, "get_product_market_data", lambda pid: {"11": {"avg_sales": 300}})
    checks = market.check_launch_products([product(), product(), product(style=None)])
    assert calls == ["ZZ0009-906"]
    assert len(checks) == 2


def test_failed_market_lookup_retries_then_raises(monkeypatch):
    sleeps = []
    monkeypatch.setattr(market.time, "sleep", sleeps.append)
    monkeypatch.setattr(market, "get_productId", lambda style: (_ for _ in ()).throw(RuntimeError("429")))
    with pytest.raises(RuntimeError, match="429"):
        market.fetch_market_data_for_style("ZZ0009-906")
    assert sleeps == [5.0, 10.0]


def candidate(name, real_price, profit, worth=True):
    size = LaunchSizeMarket("11", None, None, None, None, None, None, None, profit, "avg sale", worth, False, worth)
    shoe = LaunchProduct(name, None, "u", name, "S", None, real_price, None, None, None, None, ["11"], [])
    return LaunchCandidate(shoe, size, None)


def test_ranking_by_roi_and_by_budget():
    a, b, c = candidate("a", 100.0, 50.0), candidate("b", 200.0, 120.0), candidate("c", 150.0, 30.0)

    by_roi = launch.rank_candidates([a, b, c])
    assert [x.product.title for x in by_roi.candidates] == ["b", "a", "c"]
    assert [x.roi for x in by_roi.candidates] == [0.6, 0.5, 0.2]

    by_budget = launch.rank_candidates([a, b, c], budget=300)
    assert (by_budget.mode, [x.product.title for x in by_budget.candidates]) == ("budget", ["a", "b"])
    assert (by_budget.total_real_price, by_budget.total_profit) == (300.0, 170.0)
    assert launch.rank_candidates([a], budget=0).candidates == []
    assert launch.calculate_roi(10, 0) is None and launch.money_to_cents(1.005) == 100


def test_candidates_keep_only_each_products_best_highlighted_size():
    check = market.evaluate_product(product(), {"10.5": {"avg_sales": 150}, "11": {"avg_sales": 300}})
    [only] = launch.build_launch_candidates([check])
    assert (only.size_check.size, only.roi) == ("11", 0.5752)
    assert launch.build_launch_candidates([market.evaluate_product(product(), {"11": {"avg_sales": 100}})]) == []


def test_save_launch_products_writes_json(tmp_path):
    path = launch.save_launch_products([product()], target_sizes={"11", "10.5"}, output_path=tmp_path / "out" / "p.json")
    payload = json.loads(path.read_text())
    assert (payload["count"], payload["target_sizes"], payload["products"][0]["style_code"]) == (
        1, ["10.5", "11"], "ZZ0009-906",
    )
    assert launch.size_sort_key("XL") == 999 and launch.first_present(None, 0, 1) == 0


def test_orchestrator_scrapes_brand_then_checks_stockx(monkeypatch, tmp_path):
    from services.launch import export, orchestrator

    monkeypatch.setattr(orchestrator, "fetch_launch_products", lambda target_sizes: [product()])
    monkeypatch.setattr(market, "get_productId", lambda style: "p1")
    monkeypatch.setattr(market, "get_product_market_data", lambda pid: {"11": {"avg_sales": 300, "highest_bid": 320}})

    [only] = orchestrator.scrape_launch_candidates()
    assert (only.product.style_code, only.size_check.size, only.size_check.profit, only.roi) == ("ZZ0009-906", "11", 115.3, 0.6802)

    monkeypatch.setattr(export, "fetch_launch_products", lambda target_sizes: [product()])
    assert len(export.export_available_launch_products(output_path=tmp_path / "p.json")) == 1
