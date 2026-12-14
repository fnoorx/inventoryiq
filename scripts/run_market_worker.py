"""Run the home-PC Seller View companion. No action is the default.

Use --extension-id with the installed test-profile Chrome reader for --verify
or --run. For a one-off --verify, open the runner tab first. The older dedicated
Selenium profile remains available for diagnostics.
A dedicated limited AWS profile is required for the SQS market queues.
No StockX API keys, browser cookies or account credentials are exported.
"""

import argparse
from functools import partial
import os

from mobile_app.market import timestamp
from mobile_app.market_protocol import request_message, validate_raw
from mobile_app.market_worker import MarketWorker, create_queue_client
from mobile_app.stockx_extension_bridge import ExtensionStockxBrowser
from mobile_app.stockx_local_browser import LocalChromeStockxBrowser, create_local_driver
from services.stockx_market_history import MarketHistoryError


# This public identity was independently verified through Catalog GTIN lookup.
# The optional smoke command reads it only; it creates no inventory or orders.
VERIFY_PRODUCT = {
    "product_id": "00000000-0000-4000-8000-000000000101",
    "variant_id": "00000000-0000-4000-8000-000000000102", "variant_value": "9W",
    "stockx_url": "https://stockx.com/synthetic-test-shoe",
}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--open-browser", action="store_true", help="Open only the dedicated visible browser for manual sign-in")
    action.add_argument("--run", action="store_true", help="Consume market requests and publish read-only results")
    action.add_argument("--verify", action="store_true",
                        help="Check the known SampleX 3 / 9W Seller View locally. Open the extension runner first.")
    parser.add_argument("--chrome", help="Installed Chrome/Chromium executable")
    parser.add_argument("--chromedriver", help="Matching installed ChromeDriver executable")
    parser.add_argument("--profile", help="Dedicated limited market-worker AWS login profile")
    parser.add_argument("--extension-id", help="Installed InventoryIQ reader extension ID in Chrome's test profile")
    args = parser.parse_args(argv)
    if not args.open_browser and not args.run and not args.verify:
        print("No browser or AWS access. Use --open-browser for manual sign-in, --verify for a local check or --run for the queue worker.")
        return 0
    if args.extension_id:
        if args.open_browser or args.chrome or args.chromedriver:
            parser.error("--extension-id is for --verify/--run with the Chrome test profile")
        browser = ExtensionStockxBrowser(extension_id=args.extension_id)
    else:
        if not args.chrome or not args.chromedriver:
            parser.error("--chrome and --chromedriver are required for a visible local browser")
        browser = LocalChromeStockxBrowser(driver_factory=partial(
            create_local_driver, chrome_binary=args.chrome, chromedriver=args.chromedriver))
    try:
        if args.open_browser:
            browser.open_sign_in()
            print("Sign in manually in the dedicated Chrome window. Seller View access is not yet verified.")
            input("Press Enter here when finished to close this dedicated window: ")
            return 0
        if args.verify:
            browser.open()
            request = request_message(VERIFY_PRODUCT, "size")
            raw = browser.read(request["product"], "size", deadline=timestamp(request["expires_at"]))
            report = validate_raw(request, raw)
            if not report["observed_sales_count"] or not report["image_url"]:
                raise MarketHistoryError("The sample did not verify an image and individual seller sales.")
            print(f"Verified SampleX 3 / 9W Seller View: {report['observed_sales_count']} observed sales; "
                  f"CAD {report['observed_average_sale_price']} observed average; verified image.")
            print("History coverage is incomplete. No AWS access or inventory/marketplace writes.")
            return 0
        request_url = os.environ.get("PHONE_MARKET_REQUEST_QUEUE_URL", "")
        result_url = os.environ.get("PHONE_MARKET_RESULT_QUEUE_URL", "")
        client = create_queue_client(profile=args.profile, request_url=request_url, result_url=result_url)
        # Start the visible browser before accepting a short-lived request.
        browser.open()
        worker = MarketWorker(client=client, request_queue_url=request_url, result_queue_url=result_url, browser=browser)
        print("Local market worker started. Ctrl+C stops it.")
        while True:
            status = worker.poll_once()
            if status != "idle":
                print("Market request: " + status + ".")
    except KeyboardInterrupt:
        return 0
    except (MarketHistoryError, EOFError) as exc:
        if args.verify:
            detail = str(exc) if isinstance(exc, MarketHistoryError) else "Manual browser sign-in was not completed."
            print(f"Seller View was not verified. {detail} No market values were accepted.")
        else:
            print("The market companion stopped. Check its Chrome window, queue settings and dedicated AWS login.")
        return 1
    finally:
        browser.close()


if __name__ == "__main__":
    raise SystemExit(main())
