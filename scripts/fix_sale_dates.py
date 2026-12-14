"""One-off job: convert StockX sale dates to Toronto time.

Run as a cloud job with the deployed image:
    python -m scripts.fix_sale_dates            # preview, writes nothing
    python -m scripts.fix_sale_dates --apply    # saves, then writes the Sheet
    python -m scripts.fix_sale_dates --apply --only INV-000002 INV-800039
                                                # changes just these units

It uses the StockX token InventoryIQ saved and never refreshes it: a refresh here
would replace the token the running service holds. If StockX rejects the token the
job stops; run it again after the service's next refresh.
"""

from __future__ import annotations

import argparse
import sys

from services.credentials import load_credentials


def refresh_disabled():
    raise RuntimeError(
        "StockX token refresh is disabled in one-off jobs; run again after the service refreshes its token"
    )


def use_saved_token_without_refresh() -> None:
    from utils import stockx_api

    stockx_api.token_store.update(stockx_api.load_stockx_tokens(stockx_api.ENV_PATH))
    stockx_api.token_store["expires_at"] = None
    stockx_api.refresh_access_token = refresh_disabled


def report(result) -> str:
    head = (
        f"Sale dates converted to Toronto time: {len(result.changes)} units saved."
        if result.applied
        else f"PREVIEW, nothing saved. Would change: {len(result.changes)}"
    )
    lines = [
        head,
        f"StockX orders read: {result.orders_read} | already the Toronto date: {result.already_right}",
        f"more than a day off (not changed): {len(result.too_far)} | "
        f"order not returned by StockX: {len(result.missing_orders)}",
        f"StockX requests used: {result.requests_made}",
    ]
    if result.applied:
        sheet = result.sheet
        lines.append(f"conflicts (not saved): {', '.join(result.conflicts) or 'none'}")
        if sheet is not None:
            lines.append(
                f"Sheet cells written: {sheet.cells_written} | error: {sheet.error or 'none'} | "
                f"moved: {', '.join(sheet.moved) or 'none'} | no row: {', '.join(sheet.not_in_sheet) or 'none'}"
            )
    for title, entries in (
        ("Changed (UTC date -> Toronto date):", result.changes),
        ("More than a day off (not changed):", result.too_far),
        ("Order not returned by StockX (not changed):", result.missing_orders),
        ("Left out by --only (not changed):", result.left_out),
    ):
        if entries:
            lines.append(title)
            lines += [
                f"  {e['inventory_id']} {e['order_number']}: {e['old'] or 'blank'} -> {e.get('new', '?')}"
                for e in entries
            ]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="save the changes (default: preview)")
    parser.add_argument("--only", nargs="+", metavar="INV-ID", help="change only these inventory IDs")
    args = parser.parse_args(argv)
    # Settings (API keys, Sheet and database access) must be in the environment
    # before the StockX and Sheets modules are imported: they read them on import.
    load_credentials()
    use_saved_token_without_refresh()
    from services.stockx_sale_dates import fix_sale_dates

    only = {value.strip().upper() for value in args.only} if args.only else None
    print(report(fix_sale_dates(apply=args.apply, only=only)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
