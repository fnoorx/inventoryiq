"""Loopback-only synthetic catalog UI fixture. Never contacts StockX."""
from types import SimpleNamespace

from mobile_app.server import TEST_GTIN, create_app


PRODUCT = {
    "gtin": TEST_GTIN,
    "product_id": "11111111-1111-4111-8111-111111111111",
    "variant_id": "22222222-2222-4222-8222-222222222222",
    "title": "SYNTHETIC TEST SHOE — NOT A REAL CATALOG MATCH",
    "brand": "Test", "style_code": "TEST01-001", "variant_value": "W 10.5",
    "size": "10.5", "size_system": "us w", "is_flex_eligible": False,
    "is_direct_eligible": None, "stockx_url": "", "warnings": [],
}


def lookup(gtin):
    return {"status": "matched", "gtin": gtin, "product": {**PRODUCT, "gtin": gtin}}


if __name__ == "__main__":
    create_app(catalog=SimpleNamespace(lookup=lookup)).run(host="127.0.0.1", port=8766, debug=False, use_reloader=False)
