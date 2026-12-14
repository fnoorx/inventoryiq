"""Check the repricer's fee model against real StockX sales (read-only).

    python -m scripts.check_fees path/to/stockx_historical_seller_sales_report.csv

For each sale in a StockX sales report CSV it runs the sale price through
``payout_for_ask`` and compares the result with what StockX actually paid
(Invoice Total). It reports, per inventory type and year, how often the seller
and processing fees match the formula exactly, and every sale where the
formula promised more than StockX paid (too optimistic, which is the unsafe
direction for a floor). It reads only the file; nothing is written.

Inventory type comes from the order number: 02- Flex, 04- Standard, 06- Direct.
Older numeric order numbers don't say, so a shipping fee means Standard and no
shipping fee means Flex (marked "inferred").
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from services.repricer_fees import SHIPPING_FEE, cents, payout_for_ask, processing_fee, seller_fee


PREFIX_TYPES = {"02-": "FLEX", "04-": "STANDARD", "06-": "DIRECT"}
TOLERANCE = Decimal("0.01")
LIST_LIMIT = 40


def money(value) -> Decimal | None:
    text = (value or "").strip()
    if not text or text.upper() == "N/A":
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def sale_type(row: dict) -> tuple[str, bool]:
    """(inventory type, inferred?) for one CSV row."""
    number = (row.get("Order Number") or "").strip()
    prefixed = PREFIX_TYPES.get(number[:3])
    if prefixed:
        return prefixed, False
    shipping = money(row.get("Shipping Fee (Local)"))
    return ("STANDARD" if shipping else "FLEX"), True


def compare_sale(row: dict) -> dict:
    """One sale: actual fees and payout beside the formula's."""
    # Converted prices carry fractions of a cent (348.00051); asks are whole dollars.
    price = money(row.get("Listing Price (Local)"))
    price = cents(price) if price is not None else None
    kind, inferred = sale_type(row)
    actual = {
        "seller_fee": money(row.get("Seller Fee (Local)")),
        "processing_fee": money(row.get("Payment Processing Fee (Local)")),
        "shipping": money(row.get("Shipping Fee (Local)")) or Decimal("0"),
        "tax": sum((money(row.get(f"Tax {n} Amount (Local)")) or Decimal("0")) for n in (1, 2, 3)),
        "payout": money(row.get("Invoice Total (Local)")),
    }
    entry = {
        "order_number": (row.get("Order Number") or "").strip(),
        "year": (row.get("Invoice Date") or "")[:4],
        "type": kind,
        "inferred": inferred,
        "price": price,
        "actual": actual,
        "skipped": None,
    }
    if row.get("Listing Currency", "CAD") != "CAD" or row.get("Invoice Total Currency", "CAD") != "CAD":
        entry["skipped"] = "not CAD"
    elif price is None or price <= 0 or actual["payout"] is None:
        entry["skipped"] = "missing price or payout"
    elif kind not in SHIPPING_FEE:
        entry["skipped"] = f"no fee model for {kind}"
    if entry["skipped"]:
        return entry

    entry["formula"] = {
        "seller_fee": seller_fee(price),
        "processing_fee": processing_fee(price),
        "shipping": SHIPPING_FEE[kind],
        "payout": payout_for_ask(price, kind),
    }
    entry["optimism"] = entry["formula"]["payout"] - actual["payout"]
    return entry


def fee_matches(entry: dict, name: str) -> bool | None:
    actual = entry["actual"][name]
    if actual is None:
        return None
    return abs(actual - entry["formula"][name]) <= TOLERANCE


def report(entries: list[dict]) -> str:
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    skipped: dict[str, int] = defaultdict(int)
    for entry in entries:
        if entry["skipped"]:
            skipped[entry["skipped"]] += 1
            continue
        label = entry["type"] + (" (inferred)" if entry["inferred"] else "")
        groups[(entry["year"], label)].append(entry)

    lines = [f"Sales read: {len(entries)} | skipped: " + (", ".join(f"{n} {why}" for why, n in sorted(skipped.items())) or "none")]
    lines.append("year  type                  sales  seller fee exact  processing exact  too optimistic  worst")
    for (year, label), group in sorted(groups.items()):
        seller = [fee_matches(e, "seller_fee") for e in group]
        processing = [fee_matches(e, "processing_fee") for e in group]
        unsafe = [e for e in group if e["optimism"] > TOLERANCE]
        worst = max((e["optimism"] for e in unsafe), default=Decimal("0"))
        lines.append(
            f"{year}  {label:<20}  {len(group):>5}  {fraction(seller):>16}  {fraction(processing):>16}  "
            f"{len(unsafe):>14}  ${worst}"
        )

    unsafe = sorted(
        (e for group in groups.values() for e in group if e["optimism"] > TOLERANCE),
        key=lambda e: e["order_number"],
        reverse=True,
    )
    if unsafe:
        lines.append("")
        lines.append(f"Too optimistic (formula payout above what StockX paid), newest first, up to {LIST_LIMIT}:")
        for e in unsafe[:LIST_LIMIT]:
            a, f = e["actual"], e["formula"]
            lines.append(
                f"  {e['order_number']} {e['year']} {e['type']} ask ${e['price']}: formula ${f['payout']} vs paid ${a['payout']} "
                f"(+${e['optimism']}) | seller fee {a['seller_fee']} vs {f['seller_fee']}, processing "
                f"{a['processing_fee']} vs {f['processing_fee']}, shipping {a['shipping']} vs {f['shipping']}, tax {a['tax']}"
            )
    return "\n".join(lines)


def fraction(values: list[bool | None]) -> str:
    known = [value for value in values if value is not None]
    return f"{sum(known)}/{len(known)}" if known else "n/a"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("csv_path", help="StockX historical seller sales report (CSV)")
    args = parser.parse_args(argv)
    with open(args.csv_path, encoding="utf-8-sig", newline="") as handle:
        entries = [compare_sale(row) for row in csv.DictReader(handle)]
    print(report(entries))
    return 0


if __name__ == "__main__":
    sys.exit(main())
