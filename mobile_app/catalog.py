"""Bounded, GET-only catalog access using a local or AWS-owned access token.

Never refresh StockX tokens, write secrets, or start the bot. Reuse the existing
GTIN lookup with an explicit transport so its normal auth/writer paths stay idle.
"""

from collections import OrderedDict
import json
import os
from pathlib import Path
import re
import threading
import time

from dotenv import dotenv_values
import requests

from services.barcode_decoder import validate_gtin_check_digit


ROOT = Path(__file__).resolve().parent.parent
AWS_CONFIG_PATH = ROOT / "mobile_app/.local/stockx-aws.json"
ID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
CATALOG_PATH = re.compile(rf"/catalog/products/(?:variants/gtins/[0-9]{{8,14}}|{ID})")


class CatalogError(Exception):
    def __init__(self, message, status=503):
        super().__init__(message)
        self.status = status


def valid_gtin(value):
    return isinstance(value, str) and bool(re.fullmatch(r"(?:[0-9]{8}|[0-9]{12,14})", value)) and validate_gtin_check_digit(value)


def gtin_forms(value):
    forms = [value]
    if len(value) != 8:
        padded = value.zfill(14)
        for length in (12, 13, 14):
            if padded[:-length].strip("0") == "" and padded[-length:] not in forms:
                forms.append(padded[-length:])
    return forms


def text(value):
    value = value.strip() if isinstance(value, str) else ""
    return "" if value.upper() in {"N/A", "NA", "NULL", "NONE", "-", "—"} else value[:240]


def catalog_env_path():
    config = ROOT / "mobile_app/.local/stockx-env-path.txt"
    return Path(config.read_text(encoding="utf-8").strip()) if config.is_file() else ROOT / ".env"


def local_headers(env_path):
    # Read values without exporting .env contents into the process environment.
    values = dotenv_values(env_path, interpolate=False) if env_path.is_file() else {}
    key = os.environ.get("STOCKX_API_KEY") or values.get("STOCKX_API_KEY")
    token = os.environ.get("STOCKX_ACCESS_TOKEN") or values.get("STOCKX_ACCESS_TOKEN")
    if not key or not token:
        raise CatalogError("StockX lookup is not configured on this computer. Barcode scanning still works.")
    return {"x-api-key": key, "Authorization": f"Bearer {token}"}


def aws_headers(env_path, settings, *, token_reader=None):
    from services.worker_tokens import WorkerTokenError, login_credentials, read_aws_stockx_tokens

    if not isinstance(settings, dict) or set(settings) != {"profile", "region", "secret_id"} or any(
        not isinstance(value, str) or not value.strip() for value in settings.values()
    ):
        raise CatalogError("StockX AWS token settings are incomplete on this computer.")
    values = dotenv_values(env_path, interpolate=False) if env_path.is_file() else {}
    key = os.environ.get("STOCKX_API_KEY") or values.get("STOCKX_API_KEY")
    if not key:
        raise CatalogError("The StockX API key is not configured on this computer.")
    if token_reader is None:
        token_reader = read_aws_stockx_tokens

    def client_factory(**keys):
        import boto3
        from botocore.config import Config
        return boto3.client("secretsmanager", region_name=settings["region"],
                            config=Config(connect_timeout=3, read_timeout=6, retries={"max_attempts": 0}), **keys)

    try:
        tokens = token_reader(secret_id=settings["secret_id"],
                              credentials=lambda: login_credentials(profile=settings["profile"]),
                              client_factory=client_factory)
    except WorkerTokenError:
        raise CatalogError(f"Could not read the AWS StockX token. Sign in on this computer with aws login --profile {settings['profile']}, then retry.") from None
    access = tokens.get("access_token") if isinstance(tokens, dict) else None
    if not isinstance(access, str) or not access.strip():
        raise CatalogError("AWS returned an empty StockX access token. No token was refreshed.")
    # Only the access token reaches request headers. The refresh token is never
    # stored, exported, returned to the browser, or used to call StockX OAuth.
    return {"x-api-key": key, "Authorization": f"Bearer {access}"}


def preview_headers(env_path):
    if not AWS_CONFIG_PATH.is_file():
        return local_headers(env_path)
    try:
        settings = json.loads(AWS_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise CatalogError("StockX AWS token settings could not be read on this computer.") from None
    # Configured AWS mode must never fall back to the stale local token.
    return aws_headers(env_path, settings)


class StockxCatalog:
    def __init__(self, *, env_path=None, get=requests.get, headers_fn=preview_headers, lookup_fn=None):
        self.env_path = Path(env_path) if env_path else None
        self.get = get
        self.headers_fn = headers_fn
        self.lookup_fn = lookup_fn
        self.cache = OrderedDict()
        self.lock = threading.Lock()
        self.next_request = 0

    def lookup(self, gtin, *, deadline=None):
        if not valid_gtin(gtin):
            raise CatalogError("Enter a checksum-valid UPC/EAN/GTIN using digits only.", 400)
        key = gtin.zfill(14)
        # Serializes the small single-user preview and coalesces duplicate reads.
        with self.lock:
            cached = self.cache.get(key)
            if cached and cached[0] > time.monotonic():
                self.cache.move_to_end(key)
                payload = {**cached[1], "gtin": gtin}
                if payload["product"]:
                    payload["product"] = {**payload["product"], "gtin": gtin}
                return payload
            headers = self.headers_fn(self.env_path or catalog_env_path())
            auth_reread = False
            lookup_fn = self.lookup_fn
            if lookup_fn is None:
                from services.stockx_gtin_lookup import lookup_gtin
                lookup_fn = lookup_gtin
            variant = {}
            product_image = None

            def read_json(path):
                nonlocal headers, auth_reread, product_image
                if not CATALOG_PATH.fullmatch(path):
                    raise CatalogError("StockX returned an invalid catalog identifier.", 502)
                delay = self.next_request - time.monotonic()
                if delay > 0:
                    if deadline is not None and time.monotonic() + delay + 1 >= deadline:
                        raise CatalogError("Catalog lookup exceeded the request time limit. Retry shortly.", 502)
                    time.sleep(delay)
                self.next_request = time.monotonic() + 1
                timeout = (3, 6)
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 2:
                        raise CatalogError("Catalog lookup exceeded the request time limit. Retry shortly.", 502)
                    timeout = (min(3, remaining / 3), min(6, remaining / 2))
                try:
                    response = self.get("https://api.stockx.com/v2" + path, headers=headers,
                                        timeout=timeout, allow_redirects=False)
                except requests.RequestException:
                    raise CatalogError("StockX could not be reached. Retry the lookup.", 502) from None
                if response.status_code == 404:
                    return None
                if response.status_code == 401 and not auth_reread:
                    auth_reread = True
                    current = self.headers_fn(self.env_path or catalog_env_path())
                    if current.get("Authorization") != headers.get("Authorization"):
                        headers = current
                        return read_json(path)
                if response.status_code in {401, 403}:
                    raise CatalogError("StockX authorization is unavailable or expired on this computer. Barcode scanning still works.")
                if response.status_code == 429:
                    raise CatalogError("StockX is limiting requests. Wait a moment and retry.", 429)
                if response.status_code != 200:
                    raise CatalogError("StockX returned a temporary catalog error. Retry the lookup.", 502)
                try:
                    data = response.json()
                except ValueError:
                    raise CatalogError("StockX returned an unreadable catalog reply.", 502) from None
                if not isinstance(data, dict):
                    raise CatalogError("StockX returned an unexpected catalog reply.", 502)
                if "/variants/gtins/" in path:
                    if not re.fullmatch(ID, text(data.get("productId"))) or not re.fullmatch(ID, text(data.get("variantId"))):
                        raise CatalogError("StockX returned an incomplete product or variant identifier.", 502)
                    variant.clear()
                    variant.update(data)
                else:
                    if data.get("productId") and data["productId"] != variant.get("productId"):
                        raise CatalogError("StockX returned conflicting product identifiers. Nothing was matched.", 502)
                if "/variants/gtins/" not in path:
                    from services.stockx_market_history import MarketHistoryError, _image_url
                    media = data.get("media")
                    candidate = data.get("imageUrl") or (media.get("imageUrl") if isinstance(media, dict) else None)
                    try:
                        product_image = _image_url(candidate)
                    except MarketHistoryError:
                        product_image = None
                return data

            result = None
            for form in gtin_forms(gtin):
                result = lookup_fn(form, read_json=read_json)
                if result is not None:
                    break
            if result is None:
                payload = {"status": "not_found", "gtin": gtin, "product": None,
                           "message": "No StockX catalog match for this barcode. Nothing was guessed."}
            else:
                known = variant.get("gtins")
                identifiers = [entry.get("identifier") for entry in known if isinstance(entry, dict)] if isinstance(known, list) else []
                readable = [value for value in identifiers if valid_gtin(value)]
                if identifiers and (not readable or key not in {value.zfill(14) for value in readable}):
                    raise CatalogError("StockX returned a different GTIN. Check this label; nothing was matched.", 502)
                chart = variant.get("sizeChart") or {}
                conversion = chart.get("defaultConversion") if isinstance(chart, dict) else None
                conversion = conversion if isinstance(conversion, dict) else {}
                product = {
                    "gtin": gtin, "product_id": text(result.product_id), "variant_id": text(result.variant_id),
                    "title": text(result.title), "brand": text(result.brand), "style_code": text(result.style_id),
                    "product_type": text(result.product_type),
                    "variant_value": text(result.variant_value), "size": text(conversion.get("size")),
                    "size_system": text(conversion.get("type")), "stockx_url": text(result.stockx_url),
                    "is_flex_eligible": result.is_flex_eligible if isinstance(result.is_flex_eligible, bool) else None,
                    "is_direct_eligible": result.is_direct_eligible if isinstance(result.is_direct_eligible, bool) else None,
                    "warnings": [] if readable else ["StockX did not return GTINs for a second cross-check. Verify the box label."],
                }
                complete = all(product[field] for field in ("product_id", "variant_id", "title", "style_code", "variant_value"))
                if product_image and complete:
                    product["image_url"] = product_image
                payload = {"status": "matched" if complete else "incomplete", "gtin": gtin, "product": product,
                           "message": "Compare the product and size with the box." if complete else "StockX returned incomplete product details. This is not a confirmed match."}
            self.cache[key] = (time.monotonic() + (600 if payload["status"] == "matched" else 60), payload)
            self.cache.move_to_end(key)
            while len(self.cache) > 128:
                self.cache.popitem(last=False)
            return payload
