from dotenv import load_dotenv
from dataclasses import dataclass
import requests
import os
import threading
import time
from urllib.parse import quote_plus
from utils.performance import record_timing
from utils.stockx_api import get_valid_access_token
from utils.stockx_identity import (
    market_style_codes_match, normalize_market_style_member, split_market_style_codes,
)

ROOT_DIR = os.path.dirname(os.path.dirname(__file__))
ENV_PATH = os.path.join(ROOT_DIR, ".env")
load_dotenv(ENV_PATH)

BASE_URL = "https://api.stockx.com/v2"
REQUEST_TIMEOUT_SECONDS = 20

# StockX rate-limits bursty traffic. Multiple app operations and LAUNCH scans can
# share this module, so all StockX HTTP calls go through one process-wide gate.
STOCKX_MIN_REQUEST_INTERVAL_SECONDS = 1.0
STOCKX_MAX_RATE_LIMIT_RETRIES = 1
STOCKX_MAX_AUTH_RETRIES = 1
# Network timeouts are transient more often than they are permanent. Retry a
# request twice (three attempts total) before letting the caller decide how to
# handle that specific product.
STOCKX_MAX_NETWORK_RETRIES = 2
STOCKX_NETWORK_RETRY_DELAYS_SECONDS = (3.0, 8.0)

_stockx_request_lock = threading.Lock()
_next_stockx_request_at = 0


@dataclass(frozen=True)
class StockxMarketDetails:
    product_name: str
    style_code: str
    size: str | None
    market_data: dict


@dataclass(frozen=True)
class StockxVariantMatch:
    variant_id: str
    variant_value: str
    normalized_size: str


def get_headers():
    # The standalone job modules can load before AWS credentials are hydrated.
    api_key = os.getenv("STOCKX_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("StockX API key is not configured.")
    jwt = get_valid_access_token()
    if not jwt:
        raise RuntimeError("StockX access token is not loaded. Check InventoryIQ's StockX authentication.")
    return {
        "Authorization": f"Bearer {jwt}",
        "x-api-key": api_key
    }


def stockx_get(url, **kwargs):
    """Make one throttled StockX GET request.

    The lock spaces requests globally, even when caller code uses worker
    threads. Without this, parallel LAUNCH market checks can trigger 429s.
    """

    # A caller with a request budget passes what is left of it: no retry is sent
    # past it (the last response or error is returned/raised instead).
    max_attempts = kwargs.pop("max_attempts", None)
    kwargs.setdefault("timeout", REQUEST_TIMEOUT_SECONDS)
    rate_limit_retries = 0
    auth_retries = 0
    network_retries = 0
    attempts = 0
    started_at = time.perf_counter()

    while True:
        wait_for_stockx_slot()
        attempts += 1
        try:
            response = requests.get(url, **kwargs)
        except requests.RequestException as exc:
            if network_retries < STOCKX_MAX_NETWORK_RETRIES and may_retry(attempts, max_attempts):
                delay = STOCKX_NETWORK_RETRY_DELAYS_SECONDS[network_retries]
                network_retries += 1
                time.sleep(delay)
                continue
            record_timing(
                "stockx_get",
                started_at,
                status="network_error",
                attempts=attempts,
                auth_retries=auth_retries,
                rate_limit_retries=rate_limit_retries,
                network_retries=network_retries,
                error_type=type(exc).__name__,
            )
            # Callers that budget requests count every attempt, retries included.
            exc.stockx_attempts = attempts
            raise

        if (
            response.status_code == 401
            and auth_retries < STOCKX_MAX_AUTH_RETRIES
            and may_retry(attempts, max_attempts)
        ):
            rejected_token = bearer_token_from_headers(kwargs.get("headers"))
            refreshed_token = get_valid_access_token(rejected_token=rejected_token)
            if refreshed_token and refreshed_token != rejected_token:
                headers = dict(kwargs.get("headers") or {})
                headers["Authorization"] = f"Bearer {refreshed_token}"
                kwargs["headers"] = headers
                auth_retries += 1
                continue

        if (
            response.status_code == 429
            and rate_limit_retries < STOCKX_MAX_RATE_LIMIT_RETRIES
            and may_retry(attempts, max_attempts)
        ):
            # Retry-After is an additional server-directed delay. The retry
            # still passes through the process-wide request-start gate.
            retry_after = parse_retry_after(response.headers.get("Retry-After"))
            if retry_after:
                time.sleep(retry_after)
            rate_limit_retries += 1
            continue

        record_timing(
            "stockx_get",
            started_at,
            status=response.status_code,
            attempts=attempts,
            auth_retries=auth_retries,
            rate_limit_retries=rate_limit_retries,
            network_retries=network_retries,
        )
        response.stockx_attempts = attempts
        return response


def may_retry(attempts: int, max_attempts: int | None) -> bool:
    return max_attempts is None or attempts < max_attempts


def wait_for_stockx_slot() -> None:
    global _next_stockx_request_at

    with _stockx_request_lock:
        now = time.monotonic()
        if now < _next_stockx_request_at:
            time.sleep(_next_stockx_request_at - now)
        _next_stockx_request_at = time.monotonic() + STOCKX_MIN_REQUEST_INTERVAL_SECONDS


def bearer_token_from_headers(headers) -> str | None:
    authorization = str((headers or {}).get("Authorization") or "").strip()
    prefix = "Bearer "
    if authorization.startswith(prefix):
        return authorization[len(prefix):].strip() or None
    return None


def get_productId(style_code):
    if not split_market_style_codes(style_code):
        return None

    params = {
        "query": style_code,
        "pageNumber": 1,
        "pageSize": 5
    }
    response = stockx_get(
        f"{BASE_URL}/catalog/search",
        headers=get_headers(),
        params=params,
    )
    if response.status_code == 200:
        data = response.json()
        for product in data.get("products") or []:
            if not market_style_codes_match(style_code, product.get("styleId")):
                continue
            product_id = str(product.get("productId") or "").strip()
            if product_id:
                return product_id
        return None
    else:
        print_stockx_error("Error fetching product Id", response)
        return None


def stockx_product_url(product: dict | None, fallback_style_code: str = "") -> str:
    """Return a direct StockX URL when available, otherwise an exact-style search."""

    url_key = str((product or {}).get("urlKey") or "").strip().strip("/")
    if url_key:
        return f"https://stockx.com/{url_key}"
    style_code = str(fallback_style_code or "").strip()
    if style_code:
        return f"https://stockx.com/search?s={quote_plus(style_code)}"
    return ""


def get_variant_Id(productId, size):
    # Inventory units store normalized sizes, while StockX may return values
    # such as "M 10.0" or "US 10". Compare normalized representations.
    from services.stockx_order_sheet_sync import normalize_size

    target_size = normalize_size(size)
    matches = [
        variant
        for variant in get_product_variants(productId) or []
        if normalize_size(variant.get("variantValue")) == target_size
    ]
    if len(matches) == 1:
        return matches[0].get("variantId")
    if len(matches) > 1:
        print(f"Multiple size {size} variants found for product {productId}")
        return None
    print(f"Size {size} not found for product {productId}")
    return None

def get_product_name(productId):
    data = get_product_details(productId)
    if data is not None:
        return data["title"], data["productType"]
    return None


def get_product_details(productId):
    response = stockx_get(
        f"{BASE_URL}/catalog/products/{productId}",
        headers=get_headers(),
    )
    if response.status_code == 200:
        return response.json()
    else:
        print_stockx_error("Error fetching product details", response)
        return None


def get_product_variants(productId):
    response = stockx_get(
        f"{BASE_URL}/catalog/products/{productId}/variants",
        headers=get_headers(),
    )
    if response.status_code == 200:
        data = response.json()
        if isinstance(data, dict):
            return data.get("variants") or []
        return data
    print_stockx_error("Error fetching product variants", response)
    return None


def find_variant_matches(product_id: str, sizes: list[str]) -> list[StockxVariantMatch]:
    """Return every unique StockX variant matching any normalized visible US size."""

    from services.stockx_order_sheet_sync import normalize_size

    targets = {normalize_size(size) for size in sizes if normalize_size(size)}
    matches = []
    seen_ids = set()
    for variant in get_product_variants(product_id) or []:
        normalized = normalize_size(variant.get("variantValue"))
        variant_id = str(variant.get("variantId") or "").strip()
        if normalized not in targets or not variant_id or variant_id in seen_ids:
            continue
        seen_ids.add(variant_id)
        matches.append(
            StockxVariantMatch(
                variant_id=variant_id,
                variant_value=str(variant.get("variantValue") or "").strip(),
                normalized_size=normalized,
            )
        )
    return matches

def get_market_data(style_code, size: str = None):
    # StockX market endpoints use product/variant IDs, not Brand style codes.
    productId = get_productId(style_code)
    if not productId:
        return None

    return get_market_data_for_product(productId, size)


def get_market_data_details(
    style_code: str,
    size: str | None = None,
    product_id: str | None = None,
    product_name: str | None = None,
    variant_id: str | None = None,
) -> StockxMarketDetails | None:
    """Return market values plus the product identity used for display."""
    resolved_product_id = product_id or get_productId(style_code)
    if not resolved_product_id:
        return None

    # Search can return a related product when it has no exact result, and an
    # inventory unit can hold a stale product ID. Revalidate the resolved
    # product before using its identity or market values.
    product = get_product_details(resolved_product_id)
    if product is None:
        return None

    returned_style_code = str(product.get("styleId") or "").strip()
    if (
        not returned_style_code
        or not market_style_codes_match(style_code, returned_style_code)
    ):
        return None

    resolved_product_name = str(product.get("title") or product_name or "").strip()
    if not resolved_product_name:
        return None

    resolved_variant_id = str(variant_id or "").strip()
    if size and resolved_variant_id:
        market_data = get_product_market_data(resolved_product_id, resolved_variant_id)
        if market_data is None:
            # A persisted StockX variant can be re-keyed. Resolve it again by
            # the immutable unit's stored size rather than failing permanently.
            market_data = get_market_data_for_product(resolved_product_id, size)
    else:
        market_data = get_market_data_for_product(resolved_product_id, size)
    if market_data is None:
        return None
    return StockxMarketDetails(
        product_name=resolved_product_name,
        style_code=returned_style_code.upper(),
        size=size,
        market_data=market_data,
    )


def get_market_data_for_product(productId: str, size: str | None = None):
    # A size lookup fetches one variant. Without size, callers get all variants.
    variantId = None
    if size:
        variantId = get_variant_Id(productId, size)
        if not variantId:
            return None

    return get_product_market_data(productId, variantId)

def get_product_market_data(productId, variantId = None):
    params = {
        "currencyCode": "CAD"
    }
    # One variant is cheaper when the caller asks for a specific size.
    if variantId:
        url = f"{BASE_URL}/catalog/products/{productId}/variants/{variantId}/market-data"
        response = stockx_get(
            url,
            headers=get_headers(),
            params=params,
        )
        if response.status_code != 200:
            print_stockx_error("Error fetching variant market data", response)
            return None
        data = response.json()
        return {
            "avg_sales": to_float(data["sellFasterAmount"]),
            "highest_bid": to_float(data["highestBidAmount"]),
            "lowest_ask": to_float(data["lowestAskAmount"]),
            "flex_lowest_ask": to_float(data["flexLowestAskAmount"]),
            "beat_US": to_float(data["flexMarketData"]["beatUS"])
        }
    else:
        # Product market data returns variant IDs, so fetch variants first to
        # translate those IDs into human-readable sizes for later matching.
        variants_response = stockx_get(
            f"{BASE_URL}/catalog/products/{productId}/variants",
            headers=get_headers(),
        )
        size_map = {}
        if variants_response.status_code == 200:
            for variant in variants_response.json():
                size_map[variant["variantId"]] = variant["variantValue"]
        else:
            print_stockx_error("Error fetching product variants", variants_response)

        url = f"{BASE_URL}/catalog/products/{productId}/market-data"
        response = stockx_get(
            url,
            headers=get_headers(),
            params=params,
        )
        if response.status_code == 200:
            data = response.json()
            return {
                size_map.get(variant["variantId"], variant["variantId"]): {
                    "avg_sales": to_float(variant["sellFasterAmount"]),
                    "highest_bid": to_float(variant["highestBidAmount"]),
                    "lowest_ask": to_float(variant["lowestAskAmount"]),
                    "flex_lowest_ask": to_float(variant["flexLowestAskAmount"]),
                    "beat_US": to_float(variant["flexMarketData"]["beatUS"])
                }
                for variant in data
            }
        print_stockx_error("Error fetching product market data", response)


def print_stockx_error(message, response):
    """Print enough error detail to debug without dumping full HTML pages."""

    body = (response.text or "").replace("\n", " ").strip()
    if len(body) > 240:
        body = body[:237] + "..."
    print(f"{message}: {response.status_code} - {body}")


def parse_retry_after(value):
    """Return StockX retry delay, defaulting when the header is missing."""

    try:
        return max(float(value), 0)
    except (TypeError, ValueError):
        return 5

def to_float(value):
    try:
        return float(value)
    except (ValueError, TypeError):
        return None

if __name__ == "__main__":
    print(get_market_data("ZZ0004-913", "7W"))
