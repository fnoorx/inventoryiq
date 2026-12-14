"""Run the optional home-PC catalogue queue worker after separate activation.

No action is the default. ``--verify-local`` validates the completed FEED pair
without AWS or StockX. ``--run`` requires a dedicated limited AWS profile and
explicit queue URLs; it reads one saved style per request using StockX GETs.
It never starts legacy, refreshes StockX tokens, uploads FEED files, or writes
inventory, Sheets, or listings.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from urllib.parse import urlsplit

from mobile_app.catalogue_bridge import CatalogueBridgeError, CatalogueWorker, queue_urls
from mobile_app.catalogue_journal import CatalogueJournal
from scripts.publish_feed_snapshot import preview


def _legacy_check_unavailable(*_args, **_kwargs):
    """Do not publish the old check's mislabeled and unverified profits."""
    raise ValueError("Catalogue profitability is unavailable until the safe check is configured.")


def create_queue_client(*, profile, request_url, result_url, region="ca-central-1", session_factory=None):
    """Verify the exact limited worker identity before opening its SQS client."""
    queue_urls(request_url, result_url, region=region)
    if not isinstance(profile, str) or not profile.strip():
        raise CatalogueBridgeError("A dedicated catalogue-worker AWS profile is required.")
    try:
        import boto3
        from botocore.config import Config

        session_factory = session_factory or boto3.Session
        session = session_factory(profile_name=profile, region_name=region)
        config = Config(connect_timeout=3, read_timeout=25, retries={"total_max_attempts": 1})
        identity = session.client("sts", config=config).get_caller_identity()
        account = urlsplit(request_url).path.split("/")[1]
        if (identity.get("Account") != account
                or identity.get("Arn") != f"arn:aws:iam::{account}:user/inventory-iq-catalogue-worker"):
            raise ValueError
        return session.client("sqs", config=config)
    except Exception:
        raise CatalogueBridgeError(
            "Use the dedicated inventory-iq-catalogue-worker login for these queues; account root is refused.") from None


def make_worker(*, directory, profile, env_file=None, client_factory=create_queue_client):
    directory = Path(directory).expanduser().resolve()
    preview(directory)  # Reject a missing, mixed, or oversized pair before AWS access.
    credentials = Path(env_file) if env_file is not None else directory.parent / ".env"
    if not credentials.is_file():
        raise ValueError(f"FEED/StockX settings file is missing: {credentials}")
    from dotenv import load_dotenv

    load_dotenv(credentials, override=False)
    request_url = os.getenv("PHONE_CATALOGUE_REQUEST_QUEUE_URL", "").strip()
    result_url = os.getenv("PHONE_CATALOGUE_RESULT_QUEUE_URL", "").strip()
    queue_urls(request_url, result_url)
    if not os.getenv("STOCKX_TOKEN_SECRET_ARN") or not os.getenv("STOCKX_API_KEY"):
        raise ValueError("Configure the StockX token secret ARN and API key before starting the catalogue worker.")

    from services.worker_tokens import login_credentials, read_aws_stockx_tokens, use_shared_stockx_token
    from mobile_app.catalogue_bulk import check_page
    from mobile_app.catalogue_bulk_protocol import BulkPageJournal
    from mobile_app.live_prices import StockxLivePrices
    from mobile_app.market_search import StockxStyleCatalog

    def load_token():
        read = lambda: read_aws_stockx_tokens(credentials=lambda: login_credentials(profile=profile))
        use_shared_stockx_token(read=read)

    def bulk_check(request):
        import requests
        from services.stockx import wait_for_stockx_slot

        tokens = read_aws_stockx_tokens(credentials=lambda: login_credentials(profile=profile))
        token = tokens.get("access_token") if isinstance(tokens, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise ValueError("StockX token is unavailable.")
        headers = {"Authorization": "Bearer " + token, "x-api-key": os.environ["STOCKX_API_KEY"]}
        catalog = StockxStyleCatalog(headers_fn=lambda _: headers)

        def get(url, *, headers, params, max_attempts):
            wait_for_stockx_slot()
            return requests.get(url, headers=headers, params=params, timeout=(3, 6), allow_redirects=False)

        prices = StockxLivePrices(headers=lambda: headers, get=get)
        return check_page(directory, snapshot_id=request["snapshot_id"], style_offset=request["style_offset"],
                          variant_offset=request["variant_offset"], variants_id=request["variants_id"],
                          discount_percent=request["discount_percent"], read_json=catalog.read_json, prices=prices)

    client = client_factory(profile=profile, request_url=request_url, result_url=result_url)
    return CatalogueWorker(client=client, request_url=request_url, result_url=result_url,
                           snapshot_directory=directory, load_token=load_token, check=_legacy_check_unavailable,
                           journal=CatalogueJournal(directory / ".inventoryiq-catalogue-journal"),
                           bulk_check=bulk_check,
                           bulk_journal=BulkPageJournal(directory / ".inventoryiq-catalogue-bulk-journal"))


def main(argv=None, *, worker_factory=make_worker):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--verify-local", action="store_true", help="Validate saved FEED files without AWS access")
    action.add_argument("--run", action="store_true", help="Consume configured catalogue requests")
    parser.add_argument("--directory", type=Path, help="Directory holding the completed local FEED pair")
    parser.add_argument("--env-file", type=Path, help="Local FEED/StockX settings .env")
    parser.add_argument("--profile", help="Dedicated limited catalogue-worker AWS profile")
    parser.add_argument("--once", action="store_true", help="Process at most one queue delivery, with --run")
    args = parser.parse_args(argv)
    if not args.verify_local and not args.run:
        if args.once:
            parser.error("--once requires --run")
        print("No files, browser, AWS or StockX accessed. Use --verify-local or --run explicitly.")
        return 0
    if args.directory is None:
        parser.error("--directory is required for either action")
    if args.verify_local:
        if args.once or args.profile or args.env_file:
            parser.error("--verify-local takes only --directory")
        try:
            summary = preview(args.directory)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        print(f"Validated local FEED pair: {summary['products']} products, "
              f"{summary['new']} new, {summary['price_changes']} price changes. No AWS access.")
        return 0
    if not args.profile:
        parser.error("--run requires the dedicated catalogue-worker --profile")
    try:
        worker = worker_factory(directory=args.directory, profile=args.profile, env_file=args.env_file)
        print("Catalogue worker started. One saved style per request; Ctrl+C stops it.")
        while True:
            status = worker.poll_once()
            if status != "idle":
                print(f"Catalogue request: {status}.")
            if args.once:
                return 0
    except KeyboardInterrupt:
        return 0
    except (CatalogueBridgeError, ValueError):
        print("Catalogue worker stopped. Check its limited AWS login, queue settings and completed local FEED files.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
