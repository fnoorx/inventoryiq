"""Safe local stand-ins for the local business rehearsal (``mobile_app.rehearsal``).

Everything here is synthetic or file-backed under ``mobile_app/.local/rehearsal``:

- ``RehearsalWorkbook``: a copied Sheet with the three tabs live intake reads
  (Sales, Sales by Other, ITEMS ON HOLD), saved as one JSON file. Its Sales
  worksheet answers the gspread calls the existing services make, so the real
  Sheet writers run against it. It emulates the live Sheet's 13% Total Cost
  formula only by filling a blank Total Cost from Price Paid.
- ``fake_stockx_get``: a GET-only transport serving a tiny synthetic StockX
  catalog to the real ``StockxCatalog`` / ``StockxStyleCatalog`` parsers. It
  never opens a network connection.
- ``FakeSellerBrowser``: synthetic Seller View replies for the real
  ``StockxSellerMarket`` validator.
- ``FakeQueues`` plus ``FakePcWorkers``: in-memory SQS stand-ins and a fake
  home PC answering FEED scans and catalogue checks after a few seconds.
- ``SharedFakeSelling``: the preview's synthetic StockX selling reader
  (``mobile_app.preview_repricer.FakePreviewSelling``) over the seeded listings.

Nothing here imports the real Sheet client, the real StockX reader or boto3.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import os
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace
from uuid import uuid4


# --- copied Sheet --------------------------------------------------------------

SALES_TAB = "Sales"
OTHER_TAB = "Sales by Other"
HOLD_TAB = "ITEMS ON HOLD"
TABS = (SALES_TAB, OTHER_TAB, HOLD_TAB)
OTHER_HEADER = ["Buyer", "DOP", "DOS", "Platform", "Style Code", "Size", "Payout"]
HOLD_HEADER = ["DATE", "TYPE", "ITEM", "PRICE PAID", "TOTAL"]
_A1 = re.compile(r"([A-Z]*)(\d*)", re.ASCII)


def _column_number(letters):
    number = 0
    for character in letters:
        number = number * 26 + ord(character) - 64
    return number


def _parse_a1(cell):
    match = _A1.fullmatch(cell.strip().upper())
    if not match or not (match.group(1) or match.group(2)):
        raise ValueError(f"Unsupported copied-Sheet range {cell!r}.")
    column = _column_number(match.group(1)) if match.group(1) else None
    row = int(match.group(2)) if match.group(2) else None
    return row, column


def _cell_text(value):
    """What the Sheet shows after typing ``value`` (numbers to two decimals)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (float, Decimal)):
        return format(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
    return str(value)


def _money(text):
    try:
        amount = Decimal("".join(str(text).replace("$", "").replace(",", "").split()))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() else None


class RehearsalWorkbook:
    """The three copied tabs in one JSON file; every write saves the whole file."""

    def __init__(self, path):
        self.path = Path(path).resolve()
        self._lock = threading.RLock()
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or set(data) != set(TABS)
                or any(not isinstance(rows, list) or not rows for rows in data.values())):
            raise ValueError("The rehearsal copied Sheet must hold the Sales, Sales by Other and ITEMS ON HOLD tabs.")
        self._tabs = {name: [[_cell_text(cell) for cell in row] for row in rows] for name, rows in data.items()}
        self.sales = RehearsalWorksheet(self, SALES_TAB)

    @classmethod
    def create(cls, path, *, sales_rows, other_rows, hold_rows):
        path = Path(path)
        if path.exists():
            raise ValueError("The rehearsal copied Sheet already exists.")
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {SALES_TAB: sales_rows, OTHER_TAB: other_rows, HOLD_TAB: hold_rows}
        with path.open("x", encoding="utf-8", newline="\n") as output:
            json.dump(data, output, ensure_ascii=False, indent=0)
        return cls(path)

    def tabs(self):
        """Text rows of all three tabs, as the live tab reader returns them."""
        with self._lock:
            return {name: [row[:] for row in rows] for name, rows in self._tabs.items()}

    def _rows(self, name):
        return self._tabs[name]

    def _save(self):
        temporary = self.path.with_name(f".{self.path.name}.{uuid4().hex}.tmp")
        with temporary.open("x", encoding="utf-8", newline="\n") as output:
            json.dump(self._tabs, output, ensure_ascii=False, indent=0)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, self.path)


class RehearsalWorksheet:
    """gspread-like Sales worksheet used by the existing Sheet services."""

    id = 1

    def __init__(self, book, name):
        self._book, self._name = book, name
        self.row_count = 1000
        self.col_count = 26
        self.spreadsheet = SimpleNamespace(fetch_sheet_metadata=self._metadata,
                                           batch_update=self._refuse_structure_change)

    def _metadata(self, params=None):
        # No Sheets "table": the services append plain worksheet rows.
        return {"sheets": [{"properties": {"sheetId": self.id}, "tables": []}]}

    @staticmethod
    def _refuse_structure_change(_body):
        raise ValueError("The rehearsal copied Sheet has no table to grow.")

    @property
    def _rows(self):
        return self._book._rows(self._name)

    def get_all_values(self):
        with self._book._lock:
            width = max((len(row) for row in self._rows), default=0)
            return [row[:] + [""] * (width - len(row)) for row in self._rows]

    def row_values(self, row_number):
        with self._book._lock:
            row = self._rows[row_number - 1][:] if row_number <= len(self._rows) else []
        while row and row[-1] == "":
            row.pop()
        return row

    def col_values(self, column_number):
        with self._book._lock:
            values = [row[column_number - 1] if column_number <= len(row) else "" for row in self._rows]
        while values and values[-1] == "":
            values.pop()
        return values

    def get(self, range_name, value_render_option=None, maintain_size=False, pad_values=False):
        start, _, end = range_name.partition(":")
        start_row, start_column = _parse_a1(start)
        end_row, end_column = _parse_a1(end) if end else (start_row, start_column)
        rows = self.get_all_values()
        first, last = (start_row or 1), (end_row or len(rows))
        left, right = (start_column or 1), (end_column or max((len(r) for r in rows), default=1))
        selected = []
        for number in range(first, last + 1):
            row = rows[number - 1] if number <= len(rows) else []
            cells = row[left - 1:right]
            if pad_values:
                cells = cells + [""] * (right - left + 1 - len(cells))
            selected.append(cells)
        return selected

    def _apply(self, rows, range_name, values):
        start_row, start_column = _parse_a1(range_name.split(":", 1)[0])
        if start_row is None or start_column is None:
            raise ValueError("Write to an explicit copied-Sheet cell range.")
        for row_offset, row_values in enumerate(values):
            number = start_row + row_offset
            while len(rows) < number:
                rows.append([])
            row = rows[number - 1]
            needed = start_column - 1 + len(row_values)
            row.extend([""] * (needed - len(row)))
            for column_offset, value in enumerate(row_values):
                row[start_column - 1 + column_offset] = _cell_text(value)

    def _formulas(self, before, rows, updates):
        """Simulate the 13% formula only for a newly inserted copied Sales row."""
        from services.sheets import resolve_sheet_columns
        if self._name != SALES_TAB:
            return
        try:
            columns = resolve_sheet_columns(rows[0], required=("inventory_id", "price_paid", "total_cost"))
        except ValueError:
            return
        id_index, price_index, total_index = (columns[field] - 1 for field in
                                               ("inventory_id", "price_paid", "total_cost"))
        written = {}
        for range_name, values in updates:
            start_row, start_column = _parse_a1(range_name.split(":", 1)[0])
            for row_offset, values_row in enumerate(values):
                written.setdefault(start_row - 1 + row_offset, set()).update(
                    range(start_column - 1, start_column - 1 + len(values_row)))
        for row_index, fields in written.items():
            if row_index == 0 or not {id_index, price_index} <= fields or total_index in fields:
                continue
            old_row = before[row_index] if row_index < len(before) else []
            row = rows[row_index]
            # An ID-less historical row is evidence, not an empty append slot.
            if (any(cell.strip() for cell in old_row) or len(row) <= max(id_index, price_index)
                    or not row[id_index].strip() or (len(row) > total_index and row[total_index].strip())):
                continue
            price = _money(row[price_index])
            if price is None or price <= 0:
                continue
            row.extend([""] * (total_index + 1 - len(row)))
            row[total_index] = format((price * Decimal("1.13")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")

    def _write(self, updates):
        with self._book._lock:
            before = [row[:] for row in self._rows]
            rows = [row[:] for row in before]
            for range_name, values in updates:
                self._apply(rows, range_name, values)
            self._formulas(before, rows, updates)
            previous = self._book._tabs[self._name]
            self._book._tabs[self._name] = rows
            try:
                self._book._save()
            except Exception:
                self._book._tabs[self._name] = previous
                raise

    def update(self, values, range_name=None, **_options):
        if isinstance(values, str):  # gspread also accepts (range_name, values)
            values, range_name = range_name, values
        self._write([(range_name, values)])

    def batch_update(self, updates, **_options):
        self._write([(update["range"], update["values"]) for update in updates])

    def add_rows(self, count):
        self.row_count += count

    def add_cols(self, count):
        self.col_count += count


# --- synthetic products and catalog --------------------------------------------

def gtin_with_check_digit(body):
    """Append the GS1 check digit. Prefix 2 is reserved for internal use, so
    these synthetic barcodes never belong to a real product."""
    total = sum(int(digit) * (3 if index % 2 == 0 else 1) for index, digit in enumerate(reversed(body)))
    return body + str((10 - total % 10) % 10)


# (key, title, brand, style, size, product UUID, variant UUID, GTIN body, Seller View price)
PRODUCTS = (
    ("samplea", "Brand ModelA Sample White", "Brand", "ZZ0001-903", "10",
     "a1000000-0000-4000-8000-000000000001", "b1000000-0000-4000-8000-000000000001", "200000000001", "148"),
    ("item2", "Brand Sample E White", "Brand", "ZZ0012-914", "11",
     "a1000000-0000-4000-8000-000000000002", "b1000000-0000-4000-8000-000000000002", "200000000002", "132"),
    ("sampleb", "SampleCo SampleB Sample White", "SampleCo", "Z00001", "9",
     "a1000000-0000-4000-8000-000000000003", "b1000000-0000-4000-8000-000000000003", "200000000003", "141"),
    ("modelg", "Brand Sample G Gray", "Brand", "ZZ0015-901", "10.5",
     "a1000000-0000-4000-8000-000000000004", "b1000000-0000-4000-8000-000000000004", "200000000004", "196"),
)
SYNTHETIC_GTINS = {key: gtin_with_check_digit(body) for key, *_rest, body, _price in PRODUCTS}


def _slug(title):
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")


class _Reply:
    def __init__(self, status_code, body=None):
        self.status_code, self._body = status_code, body

    def json(self, **options):
        return json.loads(json.dumps(self._body), **options)


def fake_stockx_get(url, params=None, headers=None, timeout=None, allow_redirects=False, **_options):
    """GET-only synthetic StockX catalog; refuses any other address."""
    prefix = "https://api.stockx.com/v2"
    if not isinstance(url, str) or not url.startswith(prefix + "/catalog/"):
        raise ValueError("The rehearsal catalog serves only synthetic StockX catalog reads.")
    path = url[len(prefix):]
    by_product = {row[5]: row for row in PRODUCTS}
    if path == "/catalog/search":
        query = re.sub(r"[^0-9A-Z]", "", str((params or {}).get("query", "")).upper())
        products = [{"productId": row[5], "styleId": row[3], "title": row[1]} for row in PRODUCTS
                    if query and re.sub(r"[^0-9A-Z]", "", row[3].upper()) == query]
        return _Reply(200, {"products": products, "count": len(products)})
    match = re.fullmatch(r"/catalog/products/variants/gtins/(\d{8,14})", path)
    if match:
        wanted = match.group(1).zfill(14)
        for row in PRODUCTS:
            gtin = SYNTHETIC_GTINS[row[0]]
            if gtin.zfill(14) == wanted:
                return _Reply(200, {"productId": row[5], "variantId": row[6], "variantName": row[3],
                                    "variantValue": row[4], "isFlexEligible": False, "isDirectEligible": False,
                                    "gtins": [{"identifier": gtin, "type": "UPC"}],
                                    "sizeChart": {"defaultConversion": {"size": row[4], "type": "us m"}}})
        return _Reply(404)
    match = re.fullmatch(r"/catalog/products/([0-9a-f-]{36})(/variants)?", path)
    if match and match.group(1) in by_product:
        row = by_product[match.group(1)]
        if match.group(2):
            return _Reply(200, [{"productId": row[5], "variantId": row[6], "variantValue": row[4]}])
        return _Reply(200, {"productId": row[5], "styleId": row[3], "title": row[1], "brand": row[2],
                            "productType": "sneakers", "urlKey": _slug(row[1])})
    return _Reply(404)


def synthetic_catalogs():
    """The real catalog parsers bound to the synthetic transport (no credentials)."""
    from mobile_app.catalog import StockxCatalog
    from mobile_app.market_search import StockxStyleCatalog

    no_headers = lambda *_args, **_kwargs: {"x-api-key": "rehearsal", "Authorization": "Bearer rehearsal"}
    return (StockxCatalog(get=fake_stockx_get, headers_fn=no_headers),
            StockxStyleCatalog(get=fake_stockx_get, headers_fn=no_headers))


class FakeSellerBrowser:
    """Synthetic Seller View replies in the shape the real validator checks."""

    def __init__(self, now=None):
        self.now = now or (lambda: datetime.now(timezone.utc))

    def read(self, product, scope):
        row = next((row for row in PRODUCTS if row[5] == product.get("product_id")), None)
        if row is None:
            from services.stockx_market_history import MarketHistoryError
            raise MarketHistoryError("No synthetic Seller View data for this product.")
        product_id, variant_id, base = row[5], row[6], Decimal(row[8])
        size_scope = scope == "size"
        scope_id = variant_id if size_scope else product_id
        variables = {"market": "CA", "viewerContext": "SELLER", "currencyCode": "CAD",
                     "condition": "new-and-verified", "isVariant": size_scope}
        now = self.now().astimezone(timezone.utc)
        edges = []
        for index in range(12):
            amount = base + Decimal(index % 5) * 3 - Decimal(index % 3) * 2
            when = (now - timedelta(days=4 + index * 7, hours=index)).strftime("%Y-%m-%dT%H:%M:%SZ")
            edges.append({"node": {"amount": format(amount, "f"), "createdAt": when, "orderType": "STANDARD",
                                   "associatedVariant": {"id": variant_id, "product": {"id": product_id},
                                                         "sizeChart": {"baseSize": row[4]}}}})
        cards = {"statistics": {"cards": [
            {"cardType": "PERIOD_STATS", "primaryData": {"context": {
                "format": "currency", "value": format(base, "f"), "currency": "CAD"}}},
            {"cardType": "SALES_COUNT", "primaryData": {"context": {"format": "number", "value": "12",
                                                                     "currency": None}}},
        ]}}
        root = "variant" if size_scope else "product"

        def reply(operation, market, id_field):
            return {"operation": operation, "variables": {**variables, id_field: scope_id}, "status": 200,
                    "text": json.dumps({"data": {root: {"id": scope_id, "market": market}}})}
        return {"product_id": product_id, "viewer_context": "SELLER", "currency": "CAD", "market": "CA",
                "image_url": None, "fetched_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "replies": [reply("GetProductMarketCards", cards, "id"),
                            reply("GetProductMarketSalesByCondition", {"sales": {"edges": edges}}, "productId")]}

    def close(self):
        return None


# --- synthetic StockX selling (repricer, linking) -------------------------------

# Listing ID, style, name, size, ask, rival lowest ask. The first three are linked
# to seeded units; the fourth is an active listing waiting for a reviewed link.
LISTINGS = (
    ("93000000-0000-4000-8000-000000000001", "ZZ0001-903", "Brand ModelA Sample White", "10", "165", "158"),
    ("93000000-0000-4000-8000-000000000002", "ZZ0012-914", "Brand Sample E White", "11", "150", "139"),
    ("93000000-0000-4000-8000-000000000003", "ZZ0018-930", "Model D 1 Sample High", "9.5", "320", "312"),
    ("93000000-0000-4000-8000-000000000004", "Z00001", "SampleCo SampleB Sample White", "9", "155", "149"),
)


class SharedFakeSelling:
    """One synthetic seller account shared by every action; each factory call
    gets a fresh request budget, like a new budgeted reader."""

    def __init__(self):
        from mobile_app.preview_repricer import FakePreviewSelling
        rows = [("", listing, style, name, size, "0", ask, rival)
                for listing, style, name, size, ask, rival in LISTINGS]
        self.reader = FakePreviewSelling(rows=rows)
        self._lock = threading.Lock()

    def __call__(self, budget=200):
        with self._lock:
            self.reader.requests_made, self.reader.budget = 0, int(budget)
            return self.reader


# --- in-memory queues and the fake home PC --------------------------------------

ACCOUNT = "000000000000"
FEED_REQUEST_URL = f"https://sqs.ca-central-1.amazonaws.com/{ACCOUNT}/rehearsal-feed-requests"
FEED_RESULT_URL = f"https://sqs.ca-central-1.amazonaws.com/{ACCOUNT}/rehearsal-feed-results"
CATALOGUE_REQUEST_URL = f"https://sqs.ca-central-1.amazonaws.com/{ACCOUNT}/rehearsal-catalogue-requests"
CATALOGUE_RESULT_URL = f"https://sqs.ca-central-1.amazonaws.com/{ACCOUNT}/rehearsal-catalogue-results"


class FakeQueues:
    """Thread-safe in-memory stand-in for the SQS calls the bridges and workers make."""

    def __init__(self, max_wait=1.0):
        self._queues, self._inflight = {}, {}
        self._condition = threading.Condition()
        self.max_wait = max_wait

    def send_message(self, *, QueueUrl, MessageBody):
        with self._condition:
            self._queues.setdefault(QueueUrl, deque()).append(MessageBody)
            self._condition.notify_all()
        return {"MessageId": uuid4().hex}

    def receive_message(self, *, QueueUrl, WaitTimeSeconds=0, **_options):
        deadline = time.monotonic() + min(float(WaitTimeSeconds or 0), self.max_wait)
        with self._condition:
            while not self._queues.get(QueueUrl):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"Messages": []}
                self._condition.wait(remaining)
            body = self._queues[QueueUrl].popleft()
            receipt = uuid4().hex
            self._inflight[receipt] = (QueueUrl, body)
            return {"Messages": [{"ReceiptHandle": receipt, "Body": body}]}

    def delete_message(self, *, QueueUrl, ReceiptHandle):
        with self._condition:
            entry = self._inflight.pop(ReceiptHandle, None)
            if entry is None or entry[0] != QueueUrl:
                raise ValueError("Unknown receipt.")
        return {}


class FakeFeedSnapshot:
    """What the Research page reads as the latest completed FEED result."""

    def __init__(self):
        self._lock = threading.Lock()
        self._published = None

    def publish(self):
        with self._lock:
            self._published = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return uuid4().hex

    def __call__(self):
        with self._lock:
            if self._published is None:
                return None
            published = self._published
        from mobile_app.feed_scan import present_feed_results
        from mobile_app.feed_sync import feed_pair_id
        items = [{"product": f"Synthetic FEED product {number}", "link": f"https://ca.feed.store.example.test/synthetic-{number}",
                  "style_codes": [style], "price": price}
                 for number, (style, price) in enumerate((("ZZ0001-903", "120.00"), ("ZZ0015-901", "175.00"),
                                                          ("ZZ0012-914", "100.00")), 1)]
        snapshot = {"saved_at": published, "products": {row["link"]: row for row in items}}
        changes = {"saved_at": published, "new_products": {}, "price_changes": []}
        return {"items": present_feed_results(snapshot, changes), "published_at": published, "stale": False,
                "snapshot_id": feed_pair_id(snapshot, changes)}


class FakePcWorkers:
    """A fake home PC: answers FEED scans (with progress) and catalogue checks.

    It runs the real ``FeedScanWorker`` against the in-memory queues with a
    synthetic scraper; catalogue requests get one synthetic candidate. Stop it
    (or never start it) to see the app's "PC offline" states.
    """

    def __init__(self, queues, snapshot, *, step_seconds=2.5, steps=4, catalogue_delay=3.0):
        from mobile_app.feed_trigger import FeedScanWorker

        self.queues, self.snapshot = queues, snapshot
        self.step_seconds, self.steps, self.catalogue_delay = step_seconds, steps, catalogue_delay
        self._stop = threading.Event()
        self._threads = []
        self._catalogue_pages = {}
        self.feed_worker = FeedScanWorker(client=queues, request_url=FEED_REQUEST_URL, result_url=FEED_RESULT_URL,
                                        scrape=self._scrape, publish=snapshot.publish)

    def _scrape(self, progress):
        for step in range(1, self.steps + 1):
            if self._stop.wait(self.step_seconds):
                raise RuntimeError("Fake PC stopped.")
            progress(step, step * 12)
        return {"products": self.steps * 12, "new": 3, "price_changes": 2}

    def _loop(self, step):
        while not self._stop.is_set():
            try:
                step()
            except Exception:
                self._stop.wait(0.5)

    def _catalogue_once(self):
        from mobile_app.catalogue_bridge import parse_request, result_message, encode

        messages = self.queues.receive_message(QueueUrl=CATALOGUE_REQUEST_URL, WaitTimeSeconds=1)["Messages"]
        if not messages:
            return
        message = messages[0]
        import json
        raw = json.loads(message["Body"])
        if raw.get("version") == 2:
            self._bulk_catalogue(message)
            return
        self.queues.delete_message(QueueUrl=CATALOGUE_REQUEST_URL, ReceiptHandle=message["ReceiptHandle"])
        request = parse_request(message["Body"])
        if self._stop.wait(self.catalogue_delay):
            return
        candidate = {"style_code": request["style_code"], "product": "Synthetic catalogue match",
                     "size": "10", "estimated_profit_cad": "18.50"}
        self.queues.send_message(QueueUrl=CATALOGUE_RESULT_URL, MessageBody=encode(
            result_message(request, status="completed", candidate=candidate)))

    def _bulk_catalogue(self, message):
        from mobile_app.catalogue_bridge import encode
        from mobile_app.catalogue_bulk_protocol import parse_request, result_message
        from mobile_app.catalogue_prices import estimate_from_ask
        request = parse_request(message["Body"])
        key = (request["parent_id"], request["step"])
        saved = self._catalogue_pages.get(key)
        if saved is None:
            if self._stop.wait(self.catalogue_delay):
                return
            snapshot = self.snapshot()
            if snapshot is None or snapshot["snapshot_id"] != request["snapshot_id"]:
                result = result_message(request, error="snapshot_changed")
            elif request["style_offset"] >= len(snapshot["items"]) or request["variant_offset"] != 0:
                result = result_message(request, error="unavailable")
            else:
                item = snapshot["items"][request["style_offset"]]
                price = format(item["listed_price_cad"], "f")
                variant = {"size": "10", "lowest_ask": "200.00", "highest_bid": "180.00",
                           "flex_lowest_ask": None, "beat_us": None, "status": "available",
                           **estimate_from_ask("200.00", price, request["discount_percent"])}
                page = {"snapshot_id": request["snapshot_id"], "style_offset": request["style_offset"],
                        "style_count": len(snapshot["items"]), "variant_offset": 0,
                        "row": {"product": item["name"], "style_code": item["style_codes"][0],
                                "link": item["url"], "listed_price": price}, "status": "complete",
                        "reason": "Synthetic prices for rehearsal only.", "variants": [variant],
                        "variants_id": "a" * 64, "next_variant_offset": None, "total_variants": 1}
                result = result_message(request, page=page)
            saved = encode(result)
            self._catalogue_pages[key] = (message["Body"], saved)
        elif saved[0] != message["Body"]:
            self.queues.delete_message(QueueUrl=CATALOGUE_REQUEST_URL, ReceiptHandle=message["ReceiptHandle"])
            return
        else:
            saved = saved[1]
        if isinstance(saved, tuple):
            saved = saved[1]
        self.queues.send_message(QueueUrl=CATALOGUE_RESULT_URL, MessageBody=saved)
        self.queues.delete_message(QueueUrl=CATALOGUE_REQUEST_URL, ReceiptHandle=message["ReceiptHandle"])

    def start(self):
        for name, step in (("rehearsal-fake-feed-pc", self.feed_worker.poll_once),
                           ("rehearsal-fake-catalogue-pc", self._catalogue_once)):
            thread = threading.Thread(target=self._loop, args=(step,), name=name, daemon=True)
            thread.start()
            self._threads.append(thread)

    def close(self):
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=5)


# --- synthetic source scans ------------------------------------------------------

def fake_launch():
    return [{"name": "Synthetic LAUNCH release", "style_codes": ["ZZ0015-901"], "category": "footwear",
             "url": "https://www.store.example.test/releases", "listed_price_cad": "230.00"}]


def fake_brand(category=None):
    rows = [{"name": "Synthetic Web Store footwear", "style_codes": ["ZZ0001-903"], "category": "footwear",
             "url": "https://www.store.example.test/", "listed_price_cad": "135.00"},
            {"name": "Synthetic Web Store apparel", "style_codes": ["FN0000-010"], "category": "apparel",
             "url": "https://www.store.example.test/", "listed_price_cad": "65.00"}]
    return [row for row in rows if category in {None, row["category"]}]
