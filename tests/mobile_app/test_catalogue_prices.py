import pytest

from mobile_app.catalogue_prices import estimate_from_ask, read_style_prices


PRODUCT = "12345678-1234-1234-1234-123456789abc"
VARIANT = "abcdef12-1234-1234-1234-123456789abc"


def catalog(path, params=None):
    if path == "/catalog/search":
        return {"products": [{"productId": PRODUCT, "styleId": "AB123-100"}]}
    if path.endswith("/variants"):
        return {"variants": [{"variantId": VARIANT, "variantValue": "9"}]}
    return {"productId": PRODUCT, "styleId": "AB123-100", "title": "Shoe"}


class Prices:
    def read(self, product, variant):
        assert (product, variant) == (PRODUCT, VARIANT)
        return {"currency": "CAD", "lowest_ask": "200.00", "highest_bid": None}


def test_exact_variant_keeps_gross_prices_and_unknown_proceeds():
    result = read_style_prices("AB123-100", read_json=catalog, prices=Prices())
    assert result["variants"][0]["lowest_ask"] == "200.00"
    assert result["variants"][0]["highest_bid"] is None
    assert result["seller_payout"] is None and result["profit"] is None
    assert result["seller_history"] is None


def test_ambiguous_product_never_reads_prices():
    def ambiguous(path, params=None):
        return {"products": [{"productId": PRODUCT, "styleId": "AB123-100"},
                             {"productId": VARIANT, "styleId": "AB123-100"}]}
    assert read_style_prices("AB123-100", read_json=ambiguous, prices=Prices())["status"] == "unavailable"


def test_one_failed_variant_is_retained_as_unavailable():
    class Unavailable:
        def read(self, *args):
            raise RuntimeError("provider body")
    result = read_style_prices("AB123-100", read_json=catalog, prices=Unavailable())
    assert result["status"] == "partial"
    variant = result["variants"][0]
    assert variant["size"] == "9" and variant["status"] == "unavailable"
    assert variant["lowest_ask"] is None and variant["estimated_profit"] is None


def test_estimate_rounds_net_once_and_never_invents_missing_cost():
    estimate = estimate_from_ask("100.05", "80.00", "10")
    assert estimate["estimated_payout"] == "89.04"
    assert estimate["discounted_list_price"] == "72.00"
    assert estimate["estimated_profit"] == "17.04"
    assert estimate_from_ask("100.05", None, "10")["estimated_profit"] is None
    assert estimate_from_ask(None, "80.00", "10")["estimated_payout"] is None


def test_size_pages_are_bounded_and_reject_changed_size_list():
    variants = [{"variantId": f"abcdef12-1234-1234-1234-{index:012x}", "variantValue": str(index)}
                for index in range(6)]
    def many(path, params=None):
        if path.endswith("/variants"):
            return {"variants": variants}
        return catalog(path, params)
    class ManyPrices:
        def read(self, product, variant):
            return {"currency": "CAD", "lowest_ask": "200.00", "highest_bid": "180.00"}
    first = read_style_prices("AB123-100", read_json=many, prices=ManyPrices())
    assert len(first["variants"]) == 4 and first["next_offset"] == 4
    second = read_style_prices("AB123-100", read_json=many, prices=ManyPrices(), offset=4,
                               expected_variants_id=first["variants_id"])
    assert len(second["variants"]) == 2 and second["next_offset"] is None
    variants.reverse()
    changed = read_style_prices("AB123-100", read_json=many, prices=ManyPrices(), offset=4,
                                expected_variants_id=first["variants_id"])
    assert changed["status"] == "unavailable" and not changed["variants"]


def test_discount_boundaries_and_half_up_rounding():
    assert estimate_from_ask(None, "100.00", "0")["discounted_list_price"] == "100.00"
    assert estimate_from_ask(None, "100.00", "99.99")["discounted_list_price"] == "0.01"
    assert estimate_from_ask(None, "10.05", "50")["discounted_list_price"] == "5.03"


@pytest.mark.parametrize("discount", ["-1", "100", "101", "NaN", "Infinity", "abc", ""])
def test_invalid_discount_is_rejected(discount):
    with pytest.raises(ValueError, match="discount"):
        estimate_from_ask(None, "100.00", discount)
