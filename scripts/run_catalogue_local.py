"""Review the saved FEED catalogue or run its home-PC profitability check.

The default only validates local snapshot files. ``--check`` reads the AWS
service's current StockX token and makes read-only StockX requests; it never
refreshes the token or starts legacy. ``--scrape`` runs the existing local
Chrome scraper and changes only the local snapshot pair. Uploading the pair
to AWS is a separate operation.
"""

from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
from pathlib import Path

from scripts.run_feed_local import run as run_feed


def _discount(value: str) -> Decimal:
    try:
        amount = Decimal(value)
    except (InvalidOperation, ValueError):
        raise ValueError("Discount must be a number from 0 up to, but not including, 100.") from None
    if not amount.is_finite() or amount < 0 or amount >= 100:
        raise ValueError("Discount must be a number from 0 up to, but not including, 100.")
    return amount


def check_saved_catalogue(
    directory: Path,
    discount: str,
    *,
    env_file: Path | None = None,
    load_token=None,
    check=None,
):
    """Read one completed snapshot, then explicitly run the existing check."""
    amount = _discount(discount)
    directory = directory.expanduser().resolve()
    snapshot_path = directory / "catalogue_snapshot.json"
    from mobile_app.feed_sync import read_completed_feed_pair

    try:
        snapshot, _ = read_completed_feed_pair(snapshot_path, directory / "new_products.json")
    except OSError:
        raise ValueError("A completed FEED snapshot pair is missing or unreadable.") from None
    products = snapshot.get("products")
    if not isinstance(products, dict) or not products:
        raise ValueError("The saved FEED catalogue is empty; run the local scraper first.")

    if load_token is None:
        from dotenv import load_dotenv
        from services.worker_tokens import use_shared_stockx_token

        credentials = env_file or directory.parent / ".env"
        if not credentials.is_file():
            raise ValueError(f"FEED credentials file is missing: {credentials}")
        load_dotenv(credentials, override=False)
        load_token = use_shared_stockx_token

    from services.catalogue_profitability import check_catalogue
    from services.worker_tokens import WorkerTokenError

    try:
        load_token()
    except WorkerTokenError as exc:
        raise ValueError(str(exc)) from None
    return (check or check_catalogue)(float(amount), products=list(products.values()))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True,
                        help="Directory holding the completed FEED snapshot pair")
    parser.add_argument("--env-file", type=Path, help="Local FEED/StockX settings .env")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--scrape", action="store_true", help="Run the local visible Chrome scraper")
    action.add_argument("--check", action="store_true", help="Read InventoryIQ's StockX token from AWS and check StockX prices")
    parser.add_argument("--discount", default="0", help="Percent off FEED price for --check (default: 0)")
    args = parser.parse_args(argv)

    if not args.check and args.discount != "0":
        parser.error("--discount requires --check")
    if args.check:
        try:
            result = check_saved_catalogue(args.directory, args.discount, env_file=args.env_file)
        except ValueError as exc:
            parser.error(str(exc))
        print(f"Checked {result.scanned_style_codes} priced style codes at {result.discount_percent:g}% off; "
              f"{len(result.candidates)} profitable candidates, "
              f"{len(result.unresolved_style_codes)} unresolved, "
              f"{len(result.stockx_error_style_codes)} StockX request errors.")
        for candidate in result.candidates:
            profit = Decimal(str(candidate.estimated_profit)).quantize(Decimal("0.01"))
            print(f"{candidate.style_code} | {candidate.product} | "
                  f"size {candidate.best_size} | estimated profit CAD {profit}")
        print("Local read-only check complete. No listing, AWS object or inventory write was made.")
        return 0

    summary = run_feed(args.directory, scrape=args.scrape, env_file=args.env_file)
    print(f"Validated FEED pair: {summary['products']} products, {summary['new']} new, "
          f"{summary['price_changes']} price changes.")
    if not args.scrape:
        print("Dry run only. No browser, AWS or StockX request was made.")
    print("No AWS objects or inventory records were written.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
