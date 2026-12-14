"""Shared LAUNCH scraper settings that are safe to keep in the repo."""

from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT_DIR / "data"
LAUNCH_PRODUCTS_PATH = DATA_DIR / "launch_products.json"

LAUNCH_IN_STOCK_URL = "https://www.store.example.test/releases/in-stock"
BRAND_BASE_URL = "https://www.store.example.test"

# Sizes you care about on Brand. Filtering here avoids unnecessary StockX calls.
TARGET_SIZES = {"10.5", "11", "11.5"}

# Brand pages are cheap HTTP reads, so this can be higher than StockX workers.
BRAND_WORKERS = 8

# StockX is the slow/rate-limited part. Workers let several products progress,
# while services.stockx.stockx_get still spaces out actual HTTP requests.
STOCKX_WORKERS = 3

# Retries are for transient gateway/rate-limit failures. The delay is long
# enough to avoid immediately repeating a request that just got throttled.
STOCKX_RETRIES = 2
STOCKX_RETRY_DELAY_SECONDS = 5.0
REQUEST_TIMEOUT_SECONDS = 20

# StockX average sale is gross. Net sale estimates what you keep after fees.
STOCKX_NET_RATE = 0.89

# Simple first-pass profitability rules. Tune this after confirming real fees.
MIN_PROFIT_CAD = 40
