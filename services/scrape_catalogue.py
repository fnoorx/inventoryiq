from flask.cli import load_dotenv
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions
from selenium.webdriver.common.keys import Keys
from selenium.common.exceptions import WebDriverException, ElementClickInterceptedException, TimeoutException
from datetime import datetime
from pathlib import Path
import os
import time
import json
import threading
import signal
import re
import shutil
from decimal import Decimal, InvalidOperation
from uuid import uuid4

# PATHS
ROOT_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT_DIR / ".env"
load_dotenv(ENV_PATH)

DATA_DIR = ROOT_DIR / "data"
SNAPSHOT_PATH = DATA_DIR / "catalogue_snapshot.json"
NEW_PRODUCTS_PATH = DATA_DIR / "new_products.json"
USERNAME = os.getenv("CATALOG_USERNAME")
PASSWORD = os.getenv("CATALOG_PASSWORD")

# CREDENTIALS
def require_credentials(username, password):
    # make sure username or password are not empty; never echo either value
    missing = [name for name, value in (("CATALOG_USERNAME", username), ("CATALOG_PASSWORD", password)) if not value]
    if missing:
        raise ValueError(f"Missing {' and '.join(missing)} in .env")
    return username, password

# ------------------------------------
# SELENIUM HELPERS
# ------------------------------------
def wait_first(driver, timeout, locators):
    wait = WebDriverWait(driver, timeout)
    last_exc = None # store last exception

    # try each locator/selector in order
    for by, value in locators:
        try:
            return wait.until(expected_conditions.presence_of_element_located((by, value))) # return first  locator found
        except Exception as e: # store exception and try next
            last_exc = e
    raise last_exc

def login(driver, username, password):
    login_link = WebDriverWait(driver, 30).until(
        expected_conditions.element_to_be_clickable((By.XPATH, "//a[@title='Log in via Okta']"))
    )
    url = login_link.get_attribute("href")
    driver.get(url)

    # find username field
    username_el = wait_first(driver, 20, [
        (By.ID, "identifier"),
        (By.NAME, "identifier")
    ])
    username_el.clear()
    username_el.send_keys(username + Keys.ENTER)

    # enter 2fa (push notification)
    authenticator_button = WebDriverWait(driver, 30).until(
        expected_conditions.element_to_be_clickable((By.CSS_SELECTOR, "button[aria-label*='Select to get a push notification to the Okta Verify app.']"))
    )
    authenticator_button.click()

    # find password field
    password_el = wait_first(driver, 20, [
        (By.ID, "credentials.passcode"),
        (By.NAME, "credentials.passcode")
    ])
    password_el.clear()
    password_el.send_keys(password + Keys.ENTER)

def wait_for_home(driver, timeout=300):
    wait = WebDriverWait(driver, timeout)

    # wait for url
    wait.until(lambda d: "ca.feed.store.example.test" in d.current_url.lower())
    # wait for account menu button
    wait.until(expected_conditions.presence_of_element_located((By.CSS_SELECTOR, "button[aria-label*='Toggle My Account Menu']")))

# ABORT EVENT SETUP
def setup_abort_event():
    # return threading.event that can be set to abort scraping
    # Uses Ctrl+C (SIGINT) to trigger event
    abort_event = threading.Event()
    previous_handler = None

    def handle_sigint(sig, frame):
        print("\n🛑 Abort requested (Ctrl+C). Finishing up...")
        abort_event.set()

    try:
        previous_handler = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, handle_sigint)
    except Exception:
        pass

    return abort_event, previous_handler

def restore_signal_handler(previous_handler):
    if previous_handler is None:
        return

    try:
        signal.signal(signal.SIGINT, previous_handler)
    except Exception:
        pass

# ------------------------------------
# SCRAPING FUNCTIONS
# ------------------------------------
PRODUCT_SEL = "a.item-name-suo"
NEXT_SEL = "button[aria-label='Move to the next page']"
CATALOGUE_RANGE_RE = re.compile(
    r"\b(\d+(?:,\d{3})*)\s*[-–]\s*(\d+(?:,\d{3})*)\s+of\s+(\d+(?:,\d{3})*)\b", re.I,
)
STYLE_RE = re.compile(r"/([A-Za-z0-9]+[-_]\d{3})(?=[-_.])", re.I)
BASE_RE = re.compile(r"/([A-Za-z0-9]*\d[A-Za-z0-9]*)-", re.I)
COOKIE_OVERLAY_SEL = "div[class*='toastCookieNotice-container']"
PRICE_SELECTORS = (
    "div[class*='item-price-']",
    ".price-row > span",
    "[class*='price']",
)
PRICE_TEXT_RE = re.compile(
    r"(?:CAD\s*)?\$\s*\d[\d,]*(?:\.\d{1,2})?|\d[\d,]*(?:\.\d{1,2})?\s*CAD",
    re.IGNORECASE,
)

def load_page(driver, timeout=30, stable_for=0.8):
    # wait until at least 1 product exists, then wait until product count stops changing for 'stable_for' seconds
    wait = WebDriverWait(driver, timeout)
    wait.until(expected_conditions.presence_of_element_located((By.CSS_SELECTOR, PRODUCT_SEL)))

    end = time.time() + timeout
    last_count = -1
    stable_since = None

    while time.time() < end:
        count = len(driver.find_elements(By.CSS_SELECTOR, PRODUCT_SEL)) # find all product elements on page
        if count != last_count: # if count has changed, reset timer
            last_count = count
            stable_since = time.time()
        else:
            if stable_since and (time.time() - stable_since) >= stable_for and count > 0:
                return
        time.sleep(0.2)

# FOR COOKIE OVERLAYS
def clear_overlay_if_present(driver):
    overlays = driver.find_elements(By.CSS_SELECTOR, COOKIE_OVERLAY_SEL)
    if overlays:
        # try to click an accept/close inside it
        buttons = overlays[0].find_elements(By.CSS_SELECTOR, "button")
        for b in buttons:
            txt = (b.text or "").lower()
            if any(k in txt for k in ["understand", "accept", "agree", "ok", "got it", "close"]):
                try:
                    b.click()
                    return
                except Exception:
                    pass
        # last resort: hide overlay (works if it's purely blocking)
        driver.execute_script("arguments[0].style.display='none';", overlays[0])

def click_next_safely(driver, next_button):
    for _ in range(3):
        try:
            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", next_button)
            next_button.click()
            return True
        except ElementClickInterceptedException:
            clear_overlay_if_present(driver)
    # final fallback
    driver.execute_script("arguments[0].click();", next_button)
    return True

def urls_from_img(img, abort_event=None):
    # return all candidate urls from img attributes
    urls = []

    try:
        for attr in ("src", "data-src"):
            v = img.get_attribute(attr) or ""
            if v:
                urls.append(v)

        for attr in ("srcset", "data-srcset"):
            v = img.get_attribute(attr) or ""
            if not v:
                continue
            for part in v.split(","):
                u = part.strip().split(" ")[0].strip()
                if u:
                    urls.append(u)

    except (WebDriverException, ConnectionResetError):
        # in case of aborting, return empty list
        if abort_event is not None and abort_event.is_set():
            return []
        return[]

    return urls

def extract_style_codes(card_el, href=None, abort_event=None):
    # extract 1+ style codes from images inside a single product card
    base = None
    if href:
        m = BASE_RE.search(href)
        if m:
            base = m.group(1).lower()

    codes, seen = [], set()

    # target only images used in product tile
    imgs = card_el.find_elements(By.CSS_SELECTOR, "img[class*='item-image'], picture source")

    # fallback if needed
    if not imgs:
        imgs = card_el.find_elements(By.CSS_SELECTOR, "img")

    for img in imgs:
        if abort_event is not None and abort_event.is_set():
            break

        for url in urls_from_img(img, abort_event=abort_event):
            m = STYLE_RE.search(url)
            if not m:
                continue
            code = m.group(1).upper()

            # safeguard: match base code if available
            if base and not (code.lower().startswith(base + "-") or code.lower().startswith(base + "_")):
                continue
            if code not in seen:
                seen.add(code)
                codes.append(code)

    # Fallback: if nothing found, parse from tile HTML (often has srcset even when <img>.get_attribute misses)
    if not codes:
        try:
            html = card_el.get_attribute("innerHTML") or ""
            fallback = extract_style_codes_from_html(html, base=base)
            if fallback:
                return fallback
        except Exception:
            pass

    return ", ".join(codes)

def extract_style_codes_from_html(html, base=None):
    codes, seen = [], set()
    for m in STYLE_RE.finditer(html or ""):
        code = m.group(1).upper()
        # normalize underscore to dash for consistency
        code = code.replace("_", "-")

        if base and not code.lower().startswith(base + "-"):
            continue

        if code not in seen:
            seen.add(code)
            codes.append(code)

    return ", ".join(codes)

def wait_for_tile_to_have_code(card_el, timeout=1.5):
    end = time.time() + timeout
    while time.time() < end:
        try:
            html = card_el.get_attribute("innerHTML") or ""
        except Exception:
            return False
        if STYLE_RE.search(html):
            return True
        time.sleep(0.08)
    return False

def extract_price(card_el):
    """Return the displayed catalogue price text, if the product tile has one.

    The catalogue markup has changed between storefront versions, so this uses
    a small selector set and only accepts text that actually contains a money
    value. Numeric non-price text such as a size must not become a cost.
    """

    for selector in PRICE_SELECTORS:
        try:
            elements = card_el.find_elements(By.CSS_SELECTOR, selector)
        except Exception:
            continue

        for element in elements:
            text = price_text(element)
            match = PRICE_TEXT_RE.search(text)
            if match:
                return match.group(0).strip()
    return ""
def price_text(price_element) -> str:
    """Read a price container whose currency and cents may be separate spans."""

    try:
        spans = price_element.find_elements(By.CSS_SELECTOR, "span")
    except Exception:
        spans = []

    if spans:
        parts = []
        for span in spans:
            try:
                part = span.get_attribute("textContent") or span.text or ""
            except Exception:
                part = ""
            parts.append(str(part).strip())
        combined = "".join(parts).strip()
        if combined:
            return combined

    try:
        return (price_element.get_attribute("textContent") or price_element.text or "").strip()
    except Exception:
        return ""


def verify_final_page(driver, products, page_size):
    """Verify the storefront's last range against the distinct product URLs."""
    text = driver.execute_script("return document.body.innerText")
    ranges = set(CATALOGUE_RANGE_RE.findall(text))
    if len(ranges) != 1:
        raise RuntimeError("FEED did not show one catalogue total; the saved snapshot was not changed")

    first, last, total = (int(value.replace(",", "")) for value in ranges.pop())
    unique_count = len(build_snapshot(products))
    if not (1 <= first <= last == total and last - first + 1 == page_size and unique_count == total):
        raise RuntimeError(f"FEED showed {total} products, but the scrape could not verify the final range "
                           f"and {unique_count} unique products; the saved snapshot was not changed")


def scrape(driver, abort_event, progress=None):
    """Scrape every page. ``progress(pages_done, products_so_far)`` is optional and
    best effort: a failing callback never affects the scrape."""
    product_data = []
    driver.get("https://ca.feed.store.example.test/all-products.html?page=1")
    page = 1
    stage = "loading products"

    try:
        while True:
            if abort_event.is_set():
                raise RuntimeError("FEED scrape was interrupted; the saved snapshot was not changed")

            # load page
            stage = "loading products"
            load_page(driver, timeout=30, stable_for=0.8)
            clear_overlay_if_present(driver)

            # scrape current page
            product_links = driver.find_elements(By.CSS_SELECTOR, PRODUCT_SEL)

            for a in product_links:
                stage = "reading product tiles"
                if abort_event.is_set():
                    raise RuntimeError("FEED scrape was interrupted; the saved snapshot was not changed")

                name = a.text.strip()
                href = a.get_attribute("href")

                try:
                    card = a.find_element(By.XPATH, "./ancestor::div[contains(@class,'item-root')][1]")
                except Exception:
                    try:
                        card = a.find_element(By.XPATH, "./ancestor::article[1]")
                    except Exception:
                        card = a.find_element(By.XPATH, "./ancestor::div[.//div[contains(@class,'item-actionsWrapper')]][1]")

                driver.execute_script("arguments[0].scrollIntoView({block:'center'});", card)
                time.sleep(0.05)  # small nudge for lazy loaders

                style_codes = extract_style_codes(card, href=href, abort_event=abort_event)

                if not style_codes:
                    wait_for_tile_to_have_code(card, timeout=1.5)
                    style_codes = extract_style_codes(card, href=href, abort_event=abort_event)

                price = extract_price(card)

                product_data.append({
                    "product": name,
                    "link": href,
                    "style_codes": [code.strip() for code in style_codes.split(",") if code.strip()],
                    "price": price,
                })

            if progress is not None:
                try:
                    progress(page, len(product_data))
                except Exception:
                    pass

            # find next button
            stage = "finding the next-page button"
            try:
                next_button = WebDriverWait(driver, 10).until(
                    expected_conditions.element_to_be_clickable((By.CSS_SELECTOR, NEXT_SEL))
                )
            except TimeoutException:
                # FEED can omit Next on the last page. An enabled but unclickable
                # control cannot establish that pagination is complete.
                controls = driver.find_elements(By.CSS_SELECTOR, NEXT_SEL)
                if any(button.get_attribute("disabled") is None for button in controls):
                    raise
                next_button = None

            if next_button is None or next_button.get_attribute("disabled") is not None:
                stage = "verifying the final page"
                verify_final_page(driver, product_data, len(product_links))
                break

            first_item = product_links[0] if product_links else None
            clear_overlay_if_present(driver)
            stage = "moving to the next page"
            click_next_safely(driver, next_button)

            # wait for DOM (Data Object Model) to update
            if first_item is not None:
                stage = "waiting for the next page"
                WebDriverWait(driver, 30).until(expected_conditions.staleness_of(first_item))
            page += 1

    except KeyboardInterrupt:
        abort_event.set()
        raise RuntimeError("FEED scrape was interrupted; the saved snapshot was not changed") from None
    except (WebDriverException, ConnectionResetError) as e:
        raise RuntimeError(f"FEED scrape failed on page {page} while {stage} ({type(e).__name__}); "
                           "the saved snapshot was not changed") from None

    return product_data

# ------------------------------------
# SNAPSHOTS
# ------------------------------------
def normalize_link(link: str) -> str:
    return (link or "").lower().strip().removesuffix(".html")

def load_snapshot(snapshot_path: Path = SNAPSHOT_PATH) -> dict:
    if not snapshot_path.exists():
        return {}

    with snapshot_path.open("r", encoding="utf-8") as file:
        payload = json.load(file)

    products = payload.get("products", {})
    if not isinstance(products, dict):
        return {}

    return products

def build_snapshot(current_products: list[dict]) -> dict:
    snapshot = {}
    for product in current_products:
        key = normalize_link(product.get("link"))
        if not key:
            continue
        snapshot[key] = {
            "product": product.get("product"),
            "link": product.get("link"),
            "style_codes": product.get("style_codes", []),
            "price": product.get("price", ""),
        }
    return snapshot

def save_snapshot(current_products: list[dict], new_products: list[dict], snapshot_path: Path = SNAPSHOT_PATH, new_products_path: Path = NEW_PRODUCTS_PATH, *, price_changes: list[dict] | None = None) -> None:
    """Stage a completed pair and retain the previous pair for interrupted writes.

    Each replacement is atomic, but two files cannot be replaced as one transaction.
    A reader rejects a mixed pair by its saved_at; feed-backups holds the prior pair.
    """
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    new_products_path.parent.mkdir(parents=True, exist_ok=True)
    saved_at = datetime.now().isoformat()
    snapshot_payload = {
        "saved_at": saved_at,
        "products": build_snapshot(current_products)
    }
    changes_payload = {
        "saved_at": saved_at,
        "new_products": build_snapshot(new_products),
        "price_changes": price_changes or [],
    }
    version = uuid4().hex
    staged_snapshot = snapshot_path.with_name(f".{snapshot_path.name}.{version}.pending")
    staged_changes = new_products_path.with_name(f".{new_products_path.name}.{version}.pending")
    staged_snapshot.write_text(json.dumps(snapshot_payload, indent=2), encoding="utf-8")
    staged_changes.write_text(json.dumps(changes_payload, indent=2), encoding="utf-8")

    if snapshot_path.exists() and new_products_path.exists():
        backup = snapshot_path.parent / "feed-backups" / version
        backup.mkdir(parents=True)
        shutil.copy2(snapshot_path, backup / snapshot_path.name)
        shutil.copy2(new_products_path, backup / new_products_path.name)

    os.replace(staged_snapshot, snapshot_path)
    os.replace(staged_changes, new_products_path)

def find_new_products(previous_snapshot: dict, current_products: list[dict]) -> list[dict]:
    new_products = []
    for product in current_products:
        key = normalize_link(product.get("link"))
        if key not in previous_snapshot:
            new_products.append(product)

    return new_products

def create_driver():
    options = webdriver.ChromeOptions()

    if os.getenv("CHROME_HEADLESS", "0") == "1":
        options.add_argument("--headless=new")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--window-size=1920,1080")

    return webdriver.Chrome(options=options)

def comparable_price(value) -> Decimal | None:
    """Compare money values, ignoring currency labels and display formatting."""
    text = str(value or "").strip().upper().replace("CAD", "").replace("$", "").replace(",", "").strip()
    try:
        amount = Decimal(text)
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def find_price_changes(previous_snapshot: dict, current_products: list[dict]) -> list[dict]:
    changes = []
    for product in current_products:
        previous = previous_snapshot.get(normalize_link(product.get("link")))
        if previous is None:
            continue
        old_price = comparable_price(previous.get("price"))
        new_price = comparable_price(product.get("price"))
        # Missing prices cannot establish a price change (including old snapshots).
        if old_price is not None and new_price is not None and old_price != new_price:
            changes.append({**product, "change_type": "price_change", "old_price": previous["price"]})
    return changes

# ------------------------------------
# MAIN
# ------------------------------------
def main(*, snapshot_path: Path = SNAPSHOT_PATH, new_products_path: Path = NEW_PRODUCTS_PATH, progress=None):
    # ensure credentials are present
    username, password = require_credentials(os.getenv("CATALOG_USERNAME"), os.getenv("CATALOG_PASSWORD"))
    abort_event, previous_handler = setup_abort_event()

    # initialize web driver
    driver = None
    try:
        driver = create_driver()
        driver.get("https://ca.feed.store.example.test")
        login(driver, username, password)
        wait_for_home(driver, timeout=300)

        previous_snapshot = load_snapshot(snapshot_path)
        current_products = scrape(driver, abort_event, progress)

    finally:
        restore_signal_handler(previous_handler)
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                # if driver connection is already ended, quit will fail
                try:
                    driver.close()
                except Exception:
                    pass
                try:
                    driver.service.stop()
                except Exception:
                    pass

    if abort_event.is_set():
        raise RuntimeError("FEED scrape was interrupted; the saved snapshot was not changed")
    if not current_products:
        raise RuntimeError("FEED returned no products; the saved snapshot was not changed")

    new_products = find_new_products(previous_snapshot, current_products)
    price_changes = find_price_changes(previous_snapshot, current_products)
    save_snapshot(current_products, new_products, snapshot_path, new_products_path, price_changes=price_changes)

    print(f"Found {len(new_products)} new products.")
    print("Script complete.")

    print(new_products)
    return new_products + price_changes

if __name__ == "__main__":
    main()
