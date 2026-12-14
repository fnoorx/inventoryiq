"""Home-PC worker for the app's "Run FEED scan" button.

Nothing runs by default. ``--run`` needs, all explicit:

* ``PHONE_FEED_REQUEST_QUEUE_URL`` and ``PHONE_FEED_RESULT_QUEUE_URL`` (environment
  or the FEED ``.env``), the two FEED trigger queues;
* ``--profile`` (or ``INVENTORYIQ_FEED_TRIGGER_PROFILE``): the AWS profile of the
  limited ``inventory-iq-feed-trigger-worker`` user, which can only move messages
  on those two queues;
* ``--uploader-profile`` (or ``INVENTORYIQ_FEED_UPLOADER_PROFILE``): the profile
  of the separate ``inventory-iq-feed-uploader`` user that publishes the scraped
  pair (bucket ``inventory-iq-production-<account>``; ``--bucket`` must match).

Both identities are verified (account root is refused) before any request is
read. Missing or invalid settings print a clear error and exit with no scrape.
A request the PC picks up after its 30 s expiry is refused, never run. It does
not start legacy or write inventory, Sheets, StockX or the database. Secrets
are never printed.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from urllib.parse import urlsplit

from mobile_app.catalogue_bridge import queue_urls
from mobile_app.feed_trigger import FeedScanWorker, FeedTriggerError

REQUEST_QUEUE_ENV = "PHONE_FEED_REQUEST_QUEUE_URL"
RESULT_QUEUE_ENV = "PHONE_FEED_RESULT_QUEUE_URL"
TRIGGER_PROFILE_ENV = "INVENTORYIQ_FEED_TRIGGER_PROFILE"
UPLOADER_PROFILE_ENV = "INVENTORYIQ_FEED_UPLOADER_PROFILE"
TRIGGER_USER = "inventory-iq-feed-trigger-worker"
UPLOADER_USER = "inventory-iq-feed-uploader"


class FeedWorkerConfigError(ValueError):
    """A required setting is missing or invalid; nothing was run."""


def _verified_session(profile, user, account, *, region, session_factory):
    """Open a session for ``profile`` and require it to be exactly ``user`` in ``account``."""
    if not isinstance(profile, str) or not profile.strip():
        raise FeedWorkerConfigError(f"An AWS profile for the {user} login is required.")
    try:
        import boto3
        from botocore.config import Config

        session = (session_factory or boto3.Session)(profile_name=profile, region_name=region)
        config = Config(connect_timeout=3, read_timeout=25, retries={"total_max_attempts": 1})
        identity = session.client("sts", config=config).get_caller_identity()
        if (identity.get("Account") != account
                or identity.get("Arn") != f"arn:aws:iam::{account}:user/{user}"):
            raise ValueError
        return session, config
    except Exception:
        raise FeedWorkerConfigError(
            f"Profile '{profile}' must be the dedicated {user} login for this AWS account; "
            "account root and other identities are refused.") from None


def create_queue_client(*, profile, request_url, result_url, region="ca-central-1", session_factory=None):
    """SQS client for the exact limited trigger-worker identity."""
    try:
        queue_urls(request_url, result_url, region=region)
    except ValueError:
        raise FeedWorkerConfigError("Configure distinct FEED trigger queues in one AWS account.") from None
    account = urlsplit(request_url).path.split("/")[1]
    session, config = _verified_session(profile, TRIGGER_USER, account, region=region,
                                        session_factory=session_factory)
    return session.client("sqs", config=config)


def verify_uploader(*, profile, account, region="ca-central-1", session_factory=None):
    """Check the uploader login up front so a scan is never wasted on a publish that must fail."""
    _verified_session(profile, UPLOADER_USER, account, region=region, session_factory=session_factory)


def local_scrape(directory, *, env_file=None, run=None):
    """Return the worker's ``scrape(progress)`` callable for this PC's FEED directory.

    It runs the existing scraper (``run_feed_local.run(..., scrape=True)``), which
    rewrites the local pair only after a complete scrape and validates it.
    ``progress(pages, products)`` is called after each catalogue page; the FEED
    shows no total, so none is reported.
    """
    if run is None:
        from scripts.run_feed_local import run
    directory = Path(directory).expanduser().resolve()

    def scrape(progress):
        summary = run(directory, scrape=True, env_file=Path(env_file) if env_file else None, progress=progress)
        return {key: summary[key] for key in ("products", "new", "price_changes")}

    return scrape


def make_worker(*, directory, env_file=None, profile=None, uploader_profile=None, bucket=None,
                environment=None, client_factory=create_queue_client, uploader_check=verify_uploader,
                publish=None, scrape=None):
    """Build the production ``FeedScanWorker`` or raise ``FeedWorkerConfigError`` (no scrape, no polling)."""
    directory = Path(directory).expanduser().resolve()
    if environment is None:
        credentials = Path(env_file) if env_file else directory.parent / ".env"
        if credentials.is_file():
            from dotenv import load_dotenv

            load_dotenv(credentials, override=False)  # queue URLs and profiles may sit beside the FEED login
        environment = os.environ
    request_url = (environment.get(REQUEST_QUEUE_ENV) or "").strip()
    result_url = (environment.get(RESULT_QUEUE_ENV) or "").strip()
    if not request_url or not result_url:
        raise FeedWorkerConfigError(f"Set both {REQUEST_QUEUE_ENV} and {RESULT_QUEUE_ENV}.")
    try:
        queue_urls(request_url, result_url)
    except ValueError:
        raise FeedWorkerConfigError("Configure distinct FEED trigger queues in one AWS account.") from None
    profile = (profile or environment.get(TRIGGER_PROFILE_ENV) or "").strip()
    uploader_profile = (uploader_profile or environment.get(UPLOADER_PROFILE_ENV) or "").strip()
    if not profile:
        raise FeedWorkerConfigError(f"Pass --profile or set {TRIGGER_PROFILE_ENV} (the {TRIGGER_USER} login).")
    if not uploader_profile:
        raise FeedWorkerConfigError(
            f"Pass --uploader-profile or set {UPLOADER_PROFILE_ENV} (the {UPLOADER_USER} login).")
    if profile == uploader_profile:
        raise FeedWorkerConfigError("Use two different AWS profiles: the queue worker and the uploader.")
    account = urlsplit(request_url).path.split("/")[1]
    expected_bucket = f"inventory-iq-production-{account}"
    if bucket and bucket != expected_bucket:
        raise FeedWorkerConfigError("The FEED bucket must be this account's InventoryIQ deployment bucket.")
    client = client_factory(profile=profile, request_url=request_url, result_url=result_url)
    uploader_check(profile=uploader_profile, account=account)
    if publish is None:
        def publish():
            from scripts.publish_feed_snapshot import publish as publish_pair

            return publish_pair(directory, bucket=expected_bucket, profile=uploader_profile)
    return FeedScanWorker(client=client, request_url=request_url, result_url=result_url,
                         scrape=scrape or local_scrape(directory, env_file=env_file), publish=publish)


def serve(worker, *, once=False, stop=lambda: False, out=print):
    while not stop():
        status = worker.poll_once()
        if status != "idle":
            out(f"FEED scan request: {status}.")
        if once:
            return


def main(argv=None, *, worker_factory=make_worker):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="Consume FEED scan requests")
    parser.add_argument("--directory", type=Path, help="Directory holding the local FEED pair")
    parser.add_argument("--env-file", type=Path, help="FEED catalogue login .env")
    parser.add_argument("--profile", help=f"AWS profile of the limited {TRIGGER_USER} login")
    parser.add_argument("--uploader-profile", help=f"AWS profile of the separate {UPLOADER_USER} login")
    parser.add_argument("--bucket", help="Deployment bucket (default: inventory-iq-production-<account>)")
    parser.add_argument("--once", action="store_true", help="Process at most one queue delivery, with --run")
    args = parser.parse_args(argv)
    if not args.run:
        if args.once:
            parser.error("--once requires --run")
        print("No browser, scraper or AWS access. Use --run explicitly.")
        return 0
    if args.directory is None:
        parser.error("--directory is required with --run")
    if worker_factory is None:
        print("The FEED scan worker has no production queue or uploader configuration. Nothing ran.")
        return 2
    try:
        options = {key: value for key, value in (("profile", args.profile),
                   ("uploader_profile", args.uploader_profile), ("bucket", args.bucket)) if value}
        worker = worker_factory(directory=args.directory, env_file=args.env_file, **options)
        print("FEED scan worker started. Requests older than 30 seconds are refused; Ctrl+C stops it.")
        serve(worker, once=args.once)
        return 0
    except KeyboardInterrupt:
        return 0
    except FeedWorkerConfigError as exc:
        print(f"FEED scan worker not started: {exc} Nothing ran.")
        return 2
    except (FeedTriggerError, ValueError):
        print("FEED scan worker stopped. Check its limited AWS logins and queue settings.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
