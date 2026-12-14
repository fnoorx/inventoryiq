"""Review or run The FEED scraper on this PC using an existing snapshot directory.

The default command only validates the saved pair. --scrape opens local Chrome,
uses the nearby .env for the catalogue login, and updates that local pair only
after a complete scrape. A reviewed uploader can opt in to publish after
the same run.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from scripts.publish_feed_snapshot import preview, publish


def run(directory: Path, *, scrape: bool = False, env_file: Path | None = None, progress=None,
        publish_bucket: str | None = None, uploader_profile: str | None = None) -> dict:
    if (publish_bucket or uploader_profile) and not (scrape and publish_bucket and uploader_profile):
        raise ValueError("Publishing requires a fresh scrape, a bucket, and a dedicated uploader profile.")
    directory = directory.expanduser().resolve()
    if scrape:
        from dotenv import load_dotenv

        credentials = env_file or directory.parent / ".env"
        if not credentials.is_file():
            raise ValueError(f"FEED credentials file is missing: {credentials}")
        load_dotenv(credentials, override=False)

        from services.scrape_catalogue import main

        options = {"progress": progress} if progress is not None else {}
        main(snapshot_path=directory / "catalogue_snapshot.json",
             new_products_path=directory / "new_products.json", **options)
    summary = preview(directory)
    if publish_bucket:
        summary["published_version"] = publish(directory, bucket=publish_bucket, profile=uploader_profile)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True,
                        help="Directory holding the existing FEED snapshot pair")
    parser.add_argument("--env-file", type=Path,
                        help="Catalogue login .env; defaults to the directory's parent .env")
    parser.add_argument("--scrape", action="store_true", help="Run the local visible Chrome scraper")
    parser.add_argument("--publish", action="store_true", help="Upload the new completed scan after --scrape")
    parser.add_argument("--bucket", help="InventoryIQ deployment bucket for --publish")
    parser.add_argument("--uploader-profile", help="Dedicated AWS uploader profile for --publish")
    args = parser.parse_args()
    if args.publish and not (args.scrape and args.bucket and args.uploader_profile):
        parser.error("--publish requires --scrape, --bucket, and --uploader-profile")
    if not args.publish and (args.bucket or args.uploader_profile):
        parser.error("--bucket and --uploader-profile require --publish")

    summary = run(args.directory, scrape=args.scrape, env_file=args.env_file,
                  publish_bucket=args.bucket, uploader_profile=args.uploader_profile)
    print(f"Validated FEED pair: {summary['products']} products, {summary['new']} new, "
          f"{summary['price_changes']} price changes, {summary['bytes']} sanitized bytes.")
    if not args.scrape:
        print("Dry run only. The scraper did not run and no files changed.")
    if args.publish:
        print(f"Published completed FEED snapshot {summary['published_version']} to InventoryIQ.")
    else:
        print("No AWS objects were written.")


if __name__ == "__main__":
    main()
