"""Review or explicitly publish completed home-PC FEED files to InventoryIQ S3.

Dry-run is the default. This does not run the FEED scraper or change inventory.
The AWS profile used for --publish must be a dedicated, limited uploader.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from mobile_app.feed_sync import _sanitize_pair, publish_feed_snapshot, read_completed_feed_pair


def snapshot_files(directory: Path) -> tuple[Path, Path]:
    return directory / "catalogue_snapshot.json", directory / "new_products.json"


def preview(directory: Path) -> dict:
    snapshot, changes = snapshot_files(directory)
    sanitized_snapshot, sanitized_changes = _sanitize_pair(*read_completed_feed_pair(snapshot, changes))
    import json
    safe = json.loads(sanitized_snapshot)
    updates = json.loads(sanitized_changes)
    return {"products": len(safe["products"]), "new": len(updates["new_products"]),
            "price_changes": len(updates["price_changes"]),
            "bytes": len(sanitized_snapshot) + len(sanitized_changes)}


def publish(directory: Path, *, bucket: str, profile: str) -> str:
    if not bucket or not profile:
        raise ValueError("A target bucket and dedicated uploader profile are required.")
    import boto3
    from botocore.config import Config

    try:
        session = boto3.Session(profile_name=profile, region_name="ca-central-1")
        config = Config(connect_timeout=3, read_timeout=10, retries={"total_max_attempts": 1})
        identity = session.client("sts", config=config).get_caller_identity()
    except Exception:
        raise ValueError("Use the prepared dedicated FEED uploader AWS profile; its identity could not be verified.") from None
    account = identity.get("Account") if isinstance(identity, dict) else None
    arn = identity.get("Arn") if isinstance(identity, dict) else None
    if (not isinstance(account, str) or not account.isdigit() or len(account) != 12
            or arn != f"arn:aws:iam::{account}:user/inventory-iq-feed-uploader"):
        raise ValueError("Use the prepared inventory-iq-feed-uploader identity, not the account root or another principal.")
    if bucket != f"inventory-iq-production-{account}":
        raise ValueError("The FEED target bucket must belong to the verified inventory-iq-feed-uploader account.")
    client = session.client("s3", config=config)
    snapshot, changes = snapshot_files(directory)
    return publish_feed_snapshot(snapshot, changes, s3_client=client, bucket=bucket)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True, help="Directory containing the completed FEED JSON pair")
    parser.add_argument("--bucket", help="Existing InventoryIQ deployment bucket")
    parser.add_argument("--profile", help="Dedicated limited AWS uploader profile")
    parser.add_argument("--publish", action="store_true", help="Write sanitized objects to the FEED prefix")
    args = parser.parse_args()
    summary = preview(args.directory)
    print(f"Validated FEED pair: {summary['products']} products, {summary['new']} new, "
          f"{summary['price_changes']} price changes, {summary['bytes']} sanitized bytes.")
    if not args.publish:
        print("Dry run only. No AWS objects were written.")
        return
    version = publish(args.directory, bucket=args.bucket or "", profile=args.profile or "")
    print(f"Published complete FEED snapshot version {version} to the configured bucket.")


if __name__ == "__main__":
    main()
