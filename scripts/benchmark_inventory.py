"""Offline replay. Run python -m scripts.benchmark_inventory [SNAPSHOT.json].

Uses the UNFORMATTED_VALUE tabs of a local Sheets snapshot, never a live DB
or API. Orders are reconstructed from linked sales. Timings exclude seeding,
HTTP latency and JSON decoding. Sheet bytes model compact JSON values only.
"""

import argparse
from dataclasses import asdict, replace
from datetime import date, timedelta
from decimal import Decimal
import gc
import hashlib
import json
from pathlib import Path
from statistics import median
import time
import tracemalloc

from sqlalchemy import event

from services.daily_sync import run_daily_sync
from services.database import create_engine_for_url
from services.database_tables import inventory_units, metadata
from services.inventory_repository import InventoryRepository, SYNCED, to_money
from services.inventory_service import backfill_inventory_ids, inventory_input_from_sheet_row
from services.processed_order_repository import ProcessedOrderRepository
from services.sheets import resolve_sheet_columns
from services.stockx_history_link import choose_pairing, compute_history_links
from services.stockx_order_sheet_sync import sync_stockx_payout_ready_orders
from services.stockx_selling import Listing


def formatted(tab, dates):
    headers = tab[0]
    indices = [headers.index(name) for name in dates]
    rows = [headers]
    for raw in tab[1:]:
        row = [str(value) for value in raw]
        for index in indices:
            if index < len(raw) and isinstance(raw[index], int):
                row[index] = (date(1899, 12, 30) + timedelta(days=raw[index])).strftime("%m/%d/%Y")
        rows.append(row)
    return rows


class ReplaySheet:
    def __init__(self, rows):
        self.rows = rows
        self.bytes = 0
        self.full_size = self.size(rows)
        self.header_size = self.size(rows[:1])

    @staticmethod
    def size(values):
        return len(json.dumps(values, separators=(",", ":"), ensure_ascii=False).encode())

    def get_all_values(self):
        self.bytes += self.full_size
        return [row.copy() for row in self.rows]

    def row_values(self, number):
        assert number == 1
        self.bytes += self.header_size
        return self.rows[0].copy()


class ReplayReader:
    requests_made = 0

    def __init__(self, units):
        self.listings = [
            Listing(u.stockx_listing_id, "ACTIVE", None, "CAD", "STANDARD", "", "",
                    u.style_code, u.size, u.product_name)
            for u in units if u.stockx_listing_id and not u.order_number
        ]

    def active_listings(self):
        return self.listings


def seed(engine, rows):
    columns = resolve_sheet_columns(rows[0])
    timestamp = "2026-01-01T00:00:00.000000+00:00"
    records = []
    orders = []
    for number, row in enumerate(rows[1:], 2):
        fields = dict(zip(rows[0], row))
        values = inventory_input_from_sheet_row(row, columns)
        payout = to_money(fields["Payout"]) if fields.get("Payout") else None
        order = fields.get("Order Number") or None
        records.append(dict(
            asdict(values), inventory_id=fields["Inventory ID"], sheet_row=number,
            sheet_sync_status=SYNCED, sheet_synced_at=timestamp, created_at=timestamp, updated_at=timestamp,
            order_number=order, stockx_listing_id=fields.get("StockX Listing ID") or None,
            platform=fields["Platform"] or None, sale_date=fields["Sale Date"] or None, payout=payout,
        ))
        if order and fields["Sale Date"] and payout is not None:
            month, day, year = fields["Sale Date"].split("/")
            orders.append(dict(
                orderNumber=order, createdAt=f"{year}-{month}-{day}T16:00:00Z",
                inventoryType={"StockX DFS": "DIRECT", "StockX Flex": "FLEX"}.get(fields["Platform"], "STANDARD"),
                product={"styleId": values.style_code}, variant={"variantValue": values.size},
                payout={"totalPayout": str(payout)},
            ))
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(inventory_units.insert(), records)
    return sorted(orders, key=lambda order: order["createdAt"])


def measure(name, run, repeats, engine, sheet):
    result = run()
    digest = hashlib.sha256(repr(result).encode()).hexdigest()[:12]
    del result
    times = []
    cpu = []
    for _ in range(repeats):
        gc.collect()
        start = time.perf_counter()
        count = 0
        started_cpu = time.process_time()
        while True:
            run()
            count += 1
            elapsed = time.perf_counter() - start
            if elapsed >= 0.2:
                break
        cpu.append((time.process_time() - started_cpu) / count)
        times.append(elapsed / count)

    sql = 0

    def count_sql(conn, cursor, statement, *args):
        nonlocal sql
        if statement != "BEGIN IMMEDIATE":
            sql += 1

    with engine.connect() as conn:
        db = conn.connection.driver_connection
        before = db.total_changes
    event.listen(engine, "before_cursor_execute", count_sql)
    sheet.bytes = 0
    gc.collect()
    tracemalloc.start()
    run()
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    event.remove(engine, "before_cursor_execute", count_sql)
    print(name, dict(ms=round(median(times) * 1000, 3), cpu_ms=round(median(cpu) * 1000, 3),
                     peak_bytes=peak, sql=sql, rows_written=db.total_changes - before,
                     sheet_bytes=sheet.bytes, result=digest), flush=True)


def synthetic_tabs():
    """Generate linked sales and unsold inventory without loading a workbook."""
    rows = [["Location", "Purchase Date", "Sale Date", "Status", "Platform", "Item Type",
             "Style Code", "Product Name", "Size", "Price Paid", "Total Cost", "Payout",
             "Profit", "Margin", "Notes", "Inventory ID", "Floor Override", "Order Number",
             "StockX Listing ID"]]
    for i in range(1, 1001):
        sold = i % 3 == 0
        rows.append(["S1", "01/01/2025", "02/01/2025" if sold else "",
                     "Sold" if sold else "Inventory", "StockX" if sold else "", "Footwear",
                     f"ZZ{i:04}-000", f"Sample {i}", "9", "50.00", "56.50",
                     "75.00" if sold else "", "", "", "", f"INV-{i:06}", "",
                     f"04-SYN{i:06}" if sold else "", ""])
    other = [["Buyer", "DOP", "DOS", "Status", "Platform", "Style Code", "Item", "Size",
              "Purchase Price", "Buyers Cut", "Total Cost", "Payout", "Profit", "Paid", "Order Number"]]
    return {"Sales": rows, "Sales by Other": other}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", nargs="?", type=Path)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    tabs = synthetic_tabs() if args.snapshot is None else json.loads(args.snapshot.read_text(encoding="utf-8-sig"))["UNFORMATTED_VALUE"]
    rows = formatted(tabs["Sales"], ["Purchase Date", "Sale Date"])
    other = formatted(tabs["Sales by Other"], ["DOS"])
    sheet = ReplaySheet(rows)
    engine = create_engine_for_url("sqlite://")
    orders = seed(engine, rows)
    # Bypass configured repository constructors to isolate all writes in RAM.
    repo = InventoryRepository.__new__(InventoryRepository)
    processed = ProcessedOrderRepository.__new__(ProcessedOrderRepository)
    repo.engine = processed.engine = engine
    units = repo.list_units()
    reader = ReplayReader(units)
    unlinked = {u.inventory_id: replace(u, order_number=None) for u in units}
    cutoff = date.fromisoformat(orders[-1]["createdAt"][:10]) - timedelta(days=14)
    recent = [o for o in orders if o["createdAt"][:10] >= cutoff.isoformat()]
    print(len(units), "units,", len(orders), "orders,", len(recent), "recent", flush=True)

    def daily():
        result = run_daily_sync(sheet=sheet, repository=repo, listing_reader=reader)
        assert not result.error and not result.backfill.failures, result.failed_step
        assert not result.links.sheet_repair.error and not result.reconcile_preview.changes
        return result

    def poll():
        result = sync_stockx_payout_ready_orders(
            sheet=sheet, orders=recent, inventory_repository=repo,
            processed_order_repository=processed, listing_reader=reader,
        )
        assert len(result.already_processed) == len(recent)
        return result

    keys = set("abcdefgh")
    dense = {key: keys - {"b"} if key == "a" else keys for key in keys}
    jobs = {
        "poll": poll,
        "backfill": lambda: backfill_inventory_ids(sheet=sheet, repository=repo),
        "daily": daily,
        "already_linked": lambda: compute_history_links(orders, rows, linked, other),
        "history": lambda: compute_history_links(orders, rows, unlinked, other),
        "dense_synthetic": lambda: choose_pairing(keys, keys, dense, lambda a, b: (Decimal(a != b), 0)),
    }
    linked = {u.inventory_id: u for u in units}
    for name, run in jobs.items():
        measure(name, run, args.repeats, engine, sheet)
    with engine.connect() as conn:
        print("SQLite bytes", conn.exec_driver_sql("PRAGMA page_count").scalar()
              * conn.exec_driver_sql("PRAGMA page_size").scalar())


if __name__ == "__main__":
    main()
