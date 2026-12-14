"""One-command, password-protected HTTPS preview for testing on a real iPhone."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import tempfile
import platform
import queue
import re
import secrets
import subprocess
import threading
import urllib.request

from werkzeug.serving import make_server

from mobile_app.server import create_app
from mobile_app.inventory import LocalInventory
from mobile_app.purchase_sources import cached_purchase_source_counts
from mobile_app.preview_auth import protect_preview, validate_password
from mobile_app.market import StockxSellerMarket
from mobile_app.market_search import StockxStyleMarketSearch
from mobile_app.source_jobs import SourceScanJobs
from mobile_app.stockx_browser import OrcaStockxBrowser
from mobile_app.receipt_extraction import ReceiptProposalExtractor


# Published Windows x64 release digest from Cloudflare's official GitHub release.
CLOUDFLARED_VERSION = "2026.10.6"
CLOUDFLARED_SHA256 = "d521b3bf68982165f0d06d76732f22d9a105ef057ff3ae4c0986f3a23190950f"
CLOUDFLARED_URL = (
    "https://github.com/cloudflare/cloudflared/releases/download/"
    f"{CLOUDFLARED_VERSION}/cloudflared-windows-amd64.exe"
)
LOCAL_DIR = Path(__file__).resolve().parent / ".local"
URL_PATTERN = re.compile(r"https://[a-z0-9]+(?:-[a-z0-9]+)*\.trycloudflare\.com(?=[\s/|\"']|$)")


@contextmanager
def preview_owner_lock(path=LOCAL_DIR / "preview-owner.lock"):
    """Keep one isolated copied-Sales writer process at a time."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise RuntimeError("Another isolated phone preview already owns the test copy.") from None
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise RuntimeError("Another isolated phone preview already owns the test copy.") from None
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def isolated_workflows(inventory, *, sheet_path=None):
    """Create explicitly opted-in preview controllers and their persistent test copy."""
    from sqlalchemy import create_engine, select
    from mobile_app.cartons import IsolatedCartonPacking
    from mobile_app.direct_sales import (
        CopiedSalesSheet, FakeListingReader, IDENTITY_FIELDS, IsolatedDirectSales, SALE_FIELDS,
    )
    from mobile_app.isolated_receiving import IsolatedReceiving
    from mobile_app.isolated_sheet_retry import IsolatedSheetRetry
    from mobile_app.copied_sheet_retry import CopiedSheetRetry
    from mobile_app.listing_links import IsolatedListingLinks
    from mobile_app.isolated_reconcile_apply import IsolatedReconcileApply
    from mobile_app.shipments import IsolatedShipments
    from mobile_app.isolated_sheet_intake import FIELDS, IsolatedSheetIntake
    from mobile_app.inventory_edits import IsolatedInventoryEdits, pending_sheet_before
    from mobile_app.inventory_lifecycle import IsolatedInventoryLifecycle, validate_lifecycle_copy
    from services.database_tables import app_sale_items, app_sales
    from services.sheet_unit_writer import shows_value
    from services.inventory_service import sheet_value
    from services.sheets import SHEET_FIELD_HEADERS, resolve_sheet_columns

    path = Path(sheet_path or LOCAL_DIR / "copied-sales.json").resolve()
    allowed = (LOCAL_DIR.resolve(), (Path(__file__).resolve().parents[1] / "tmp").resolve(),
               Path(tempfile.gettempdir()).resolve())
    if not any(path.is_relative_to(root) for root in allowed):
        raise ValueError("Copied Sales file must be in preview .local or a test temporary directory.")
    repository = inventory.repository
    units = repository.list_units()
    if not path.exists() and any(unit.sheet_sync_status == "synced" for unit in units):
        raise ValueError("Copied Sales file is missing while test units claim Sheet sync; reconcile first.")
    path.parent.mkdir(parents=True, exist_ok=True)
    headers = [SHEET_FIELD_HEADERS[field] for field in FIELDS]
    headers += ["Sale Date", "Platform", "Payout", "Order Number", "Profit", "Margin", "Floor Override"]
    sheet = CopiedSalesSheet([headers], persistence_path=path)
    rows = sheet.get_all_values()
    columns = resolve_sheet_columns(rows[0], required=FIELDS)
    id_index = columns["inventory_id"] - 1
    by_id = {row[id_index].strip().upper(): row for row in rows[1:]
             if len(row) > id_index and row[id_index].strip()}
    units_by_id = {unit.inventory_id: unit for unit in units}
    if set(by_id) - set(units_by_id):
        raise ValueError("Copied Sales contains an ID absent from the isolated database.")
    with repository.engine.connect() as connection:
        awaiting_rows = connection.execute(select(app_sales, app_sale_items.c.inventory_id).join(
            app_sale_items, app_sale_items.c.sale_id == app_sales.c.sale_id).where(
            app_sale_items.c.released_at.is_(None),
            app_sales.c.mirror_state == "awaiting_net")).mappings().all()
    awaiting_by_id = {}
    for sale in awaiting_rows:
        inventory_id = sale["inventory_id"]
        if inventory_id in awaiting_by_id:
            raise ValueError("More than one held sale claims the same test inventory ID.")
        awaiting_by_id[inventory_id] = sale
    for unit in units:
        with repository.engine.connect() as connection:
            if validate_lifecycle_copy(connection, unit.inventory_id, rows):
                continue
            if set(unit.pending_sheet_fields) & {"__delete__", "__restore__"}:
                raise ValueError("Pending Delete/Restore has no valid review record.")
            edit_before = pending_sheet_before(connection, unit.inventory_id)
        row = by_id.get(unit.inventory_id)
        if row is None:
            if edit_before is not None:
                raise ValueError("A pending edited test unit is missing from copied Sales.")
            if unit.sheet_sync_status == "synced":
                raise ValueError("A synced test unit is missing from copied Sales.")
            continue
        expected = IsolatedSheetIntake._expected(edit_before if edit_before is not None else vars(unit))
        if edit_before is not None:
            current_expected = IsolatedSheetIntake._expected(vars(unit))
            floor_column = (resolve_sheet_columns(rows[0], required=("floor_override",))["floor_override"]
                            if "floor_override" in unit.pending_sheet_fields else None)
            def matches(values, floor):
                return (all(sheet_value(row, columns[field]) == value for field, value in values.items())
                        and (floor_column is None or shows_value("payout", sheet_value(row, floor_column), floor)))
            if matches(expected, edit_before["floor_override"]):
                pass
            elif matches(current_expected, unit.floor_override):
                expected = current_expected
            else:
                raise ValueError("Copied Sales conflicts with the reviewed inventory edit.")
        pending = set(unit.pending_sheet_fields)
        held_old = None
        held_sale = awaiting_by_id.get(unit.inventory_id)
        if held_sale is not None:
            try:
                held_old = json.loads(held_sale["old_values_json"])
                sale_columns = resolve_sheet_columns(rows[0], required=(
                    *SALE_FIELDS, "order_number"))
            except (ValueError, TypeError, KeyError):
                raise ValueError("Held test sale needs reconciliation before preview startup.") from None
            if (not isinstance(held_old, dict) or held_sale["state"] != "sold"
                    or held_sale["channel"] != "direct" or held_sale["net_received"] is not None
                    or unit.status != "Sold" or unit.payout is not None or pending
                    or any(getattr(unit, field) != held_old.get(field) for field in IDENTITY_FIELDS)
                    or not all(shows_value(field, sheet_value(row, sale_columns[field]), held_old.get(field))
                               for field in (*SALE_FIELDS, "order_number"))):
                raise ValueError("Held test sale conflicts with copied Sales; reconcile first.")
        for field, value in expected.items():
            shown = row[columns[field] - 1] if len(row) >= columns[field] else ""
            if field == "status" and held_old is not None and shown == held_old.get("status"):
                continue
            if field == "status" and "status" in pending:
                if shown in {"Pending", "Inventory", "Consigned", "On Hold", "Personal", "Sold"}:
                    continue
            if shown != value:
                raise ValueError("Copied Sales conflicts with the isolated database; reconcile first.")
    engine = create_engine(f"sqlite:///{Path(repository.database_path).as_posix()}")
    scope = {"engine": engine, "scope": "isolated_test", "test_database_path": repository.database_path}
    repository_scope = {**scope, "engine": repository.engine}
    copied_retry = CopiedSheetRetry(**repository_scope, sheet=sheet)
    inventory.enable_sheet_intake(IsolatedSheetIntake(repository=repository, scope="isolated_test",
                                                       test_database_path=repository.database_path, sheet=sheet))
    return {"engine": engine, "sheet": sheet,
            "receiving": IsolatedReceiving(**scope, sheet=sheet),
            "direct_sales": IsolatedDirectSales(**scope, sheet=sheet, listing_reader=FakeListingReader()),
            "carton_packing": IsolatedCartonPacking(**scope),
            "shipments": IsolatedShipments(**scope),
            "sheet_retry": IsolatedSheetRetry(**repository_scope, retry_fn=copied_retry),
            "listing_links": IsolatedListingLinks(**repository_scope, sheet=sheet, listings=()),
            "reconcile_apply": IsolatedReconcileApply(**scope, sheet=sheet),
            "inventory_edits": IsolatedInventoryEdits(**scope),
            "inventory_lifecycle": IsolatedInventoryLifecycle(**scope, sheet=sheet, listing_reader=FakeListingReader())}


def feed_snapshot_directory(config: Path = LOCAL_DIR / "feed-snapshot-dir.txt") -> Path:
    """Use the operator's existing home-PC files without copying them."""
    if not config.is_file():
        return Path(__file__).resolve().parents[1] / "data"
    value = config.read_text(encoding="utf-8").strip()
    if not value:
        raise ValueError("The local FEED snapshot directory is blank.")
    return Path(value).expanduser()


def load_password(directory: Path = LOCAL_DIR) -> str:
    path = directory / "preview-password.txt"
    if path.exists():
        return validate_password(path.read_text(encoding="utf-8").strip())
    password = f"{secrets.randbelow(1_000_000):06d}"
    directory.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as output:
        output.write(password + "\n")
    return password


def ensure_cloudflared(directory: Path = LOCAL_DIR) -> Path:
    if platform.system() != "Windows" or platform.machine().lower() not in {"amd64", "x86_64"}:
        raise RuntimeError("Automatic helper setup currently supports Windows x64 only.")
    target = directory / f"cloudflared-{CLOUDFLARED_VERSION}.exe"
    if target.exists():
        if hashlib.sha256(target.read_bytes()).hexdigest() != CLOUDFLARED_SHA256:
            raise RuntimeError("Local cloudflared checksum mismatch. The helper was not executed or overwritten.")
        return target
    print("Downloading the verified Cloudflare helper (~53 MiB). First run may take a minute.", flush=True)
    request = urllib.request.Request(CLOUDFLARED_URL, headers={"User-Agent": "Inventoryiq-Phone-Lab"})
    with urllib.request.urlopen(request, timeout=90) as response:
        data = response.read(65 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != CLOUDFLARED_SHA256:
        raise RuntimeError("Cloudflare download checksum mismatch. Nothing was installed or executed.")
    directory.mkdir(parents=True, exist_ok=True)
    # Don't replace an unrelated file or leave a partly downloaded executable.
    with target.open("xb") as output:
        output.write(data)
    return target


def protected_tunnel_command(executable: Path, port: int) -> list[str]:
    return [
        str(executable), "tunnel", "--no-autoupdate",
        "--url", f"http://127.0.0.1:{port}",
    ]


def preview_url(line: str) -> str | None:
    match = URL_PATTERN.search(line)
    return match.group(0) if match else None


def run_preview(executable: Path, password: str, port: int = 8765) -> None:
    password = validate_password(password)
    # Public Brand source modules import the bot's older StockX modules. Block
    # their import-time dotenv calls without changing later process settings.
    previous_dotenv = os.environ.get("PYTHON_DOTENV_DISABLED")
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    try:
        from mobile_app.brand_scans import scan_brand_sources
    finally:
        if previous_dotenv is None:
            os.environ.pop("PYTHON_DOTENV_DISABLED", None)
        else:
            os.environ["PYTHON_DOTENV_DISABLED"] = previous_dotenv
    inventory = LocalInventory()
    workflows = isolated_workflows(inventory) if os.environ.get("INVENTORYIQ_ISOLATED_WORKFLOWS") == "1" else None
    local_push = None
    if os.environ.get("INVENTORYIQ_LOCAL_PUSH_ENABLED") == "1":
        if workflows is None:
            raise RuntimeError("Local device alerts require the isolated phone workflows.")
        contact_file = LOCAL_DIR / "push-contact.txt"
        if not contact_file.is_file():
            raise RuntimeError("Put the local Web Push contact in ignored .local/push-contact.txt.")
        from mobile_app.local_push import LocalPreviewPush
        local_push = LocalPreviewPush(engine=workflows["engine"],
            test_database_path=inventory.repository.database_path, local_dir=LOCAL_DIR,
            contact=contact_file.read_text(encoding="utf-8").strip(), enabled=True)
    activity_browser = None
    operations_browser = None
    if workflows:
        from mobile_app.activity import ActivityBrowser
        from mobile_app.operations import OperationsBrowser
        activity_browser = ActivityBrowser(workflows["engine"])
        operations_browser = OperationsBrowser(workflows["engine"])
    repricer_app = None
    if workflows:
        # Synthetic StockX data and an in-memory Sheet only; never the real reader or Sheet.
        from mobile_app.preview_repricer import preview_app_repricer
        repricer_app = preview_app_repricer(inventory.repository.database_path)
    receipt_extractor = None
    if os.environ.get("INVENTORYIQ_RECEIPT_PHOTOS_ENABLED") == "1":
        if not os.environ.get("OPENAI_API_KEY"):
            raise RuntimeError("Receipt photos require an OpenAI API key in the preview process environment.")
        from openai import OpenAI
        receipt_extractor = ReceiptProposalExtractor(client=OpenAI(), enabled=True)
    market = StockxSellerMarket(OrcaStockxBrowser())
    def find_unit(inventory_id):
        units = inventory.browse(query=inventory_id, limit=50)["units"]
        return next((unit for unit in units if unit["inventory_id"] == inventory_id), None)

    feed_directory = feed_snapshot_directory()
    source_scans = SourceScanJobs(
        launch_runner=lambda: scan_brand_sources("launch"),
        brand_runner=lambda category: scan_brand_sources("brand_catalogue", category=category),
        feed_snapshot=feed_directory / "catalogue_snapshot.json",
        feed_changes=feed_directory / "new_products.json",
    )
    app = create_app(trust_preview_proxy=True, inventory=inventory, inventory_browser=inventory,
                     purchase_sources=cached_purchase_source_counts, market=market,
                     market_search=StockxStyleMarketSearch(seller_market=market, inventory_lookup=find_unit),
                     source_scans=source_scans, activity_browser=activity_browser,
                     operations_browser=operations_browser, repricer_app=repricer_app,
                     receipt_extractor=receipt_extractor,
                     push_config=local_push.config if local_push else None,
                     push_store=local_push.subscriptions if local_push else None,
                     local_push=local_push,
                     receiving=workflows["receiving"] if workflows else None,
                     direct_sales=workflows["direct_sales"] if workflows else None,
                     carton_packing=workflows["carton_packing"] if workflows else None,
                     shipments=workflows["shipments"] if workflows else None,
                     inventory_edits=workflows["inventory_edits"] if workflows else None,
                     inventory_lifecycle=workflows["inventory_lifecycle"] if workflows else None,
                     sheet_retry=workflows["sheet_retry"] if workflows else None,
                     listing_links=workflows["listing_links"] if workflows else None,
                     reconcile_apply=workflows["reconcile_apply"] if workflows else None)
    # Register the gate BEFORE serving or opening the tunnel. A gate failure
    # must never expose the scanner, image endpoints, or print target.
    protect_preview(app, password)
    server = make_server("127.0.0.1", port, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    tunnel = None
    try:
        tunnel = subprocess.Popen(
            protected_tunnel_command(executable, server.server_port),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        print("Starting password-protected phone preview. No business credentials or data are loaded.", flush=True)
        print("Your six-digit password is in mobile_app/.local/preview-password.txt (not printed in logs).", flush=True)
        print("Keep this terminal open. Ctrl+C stops the link and local server.", flush=True)
        found_url = None
        lines = queue.Queue()

        def read_tunnel_output():
            try:
                for line in tunnel.stdout:
                    lines.put(line)
            finally:
                lines.put(None)

        threading.Thread(target=read_tunnel_output, daemon=True).start()
        # Blocking on a pipe readline can defer Ctrl+C indefinitely on Windows.
        # Keep the main thread in a bounded queue wait, even when the tunnel is idle.
        while True:
            try:
                line = lines.get(timeout=0.3)
            except queue.Empty:
                if tunnel.poll() is not None:
                    break
                continue
            if line is None:
                break
            candidate = preview_url(line)
            if candidate and found_url is None:
                found_url = candidate
                if local_push is not None:
                    local_push.bind_origin(candidate)
                print(f"\nOpen in iPhone Safari: {found_url}", flush=True)
                print("Enter your six-digit preview password. No email PIN is needed.", flush=True)
                print("The link may take a few seconds to connect. Camera and print tests are unchanged.", flush=True)
                print("A new link on restart has separate device-local test history.\n", flush=True)
            if "Registered tunnel connection" in line:
                print("Tunnel connected. The phone preview is ready.", flush=True)
            elif "ERR" in line:
                # No tunnel credentials/tokens are printed or written to a log.
                print("Cloudflare reported a connection error; waiting for reconnect.", flush=True)
        code = tunnel.wait()
        if code != 0 or not found_url:
            raise RuntimeError(f"Tunnel exited (code {code}); the preview has been stopped.")
    except KeyboardInterrupt:
        print("\nStopping phone preview...", flush=True)
    finally:
        if tunnel is not None and tunnel.poll() is None:
            tunnel.terminate()
            try:
                tunnel.wait(timeout=10)
            except subprocess.TimeoutExpired:
                tunnel.kill()
                tunnel.wait(timeout=5)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        try:
            market.close()
        except (ValueError, OSError):
            pass  # Orca may already be closed; never stop unrelated browser tabs.
        source_scans.close()
        if workflows:
            workflows["engine"].dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--install-only", action="store_true", help="Download/verify the local helper without starting a tunnel")
    args = parser.parse_args()
    try:
        if not 1 <= args.port <= 65535:
            parser.error("Port must be between 1 and 65535.")
        if args.install_only:
            helper = ensure_cloudflared()
            print("Verified Cloudflare helper ready. No tunnel was started.")
            return
        helper = ensure_cloudflared()
        password = load_password()
        if os.environ.get("INVENTORYIQ_ISOLATED_WORKFLOWS") == "1":
            with preview_owner_lock():
                run_preview(helper, password, args.port)
        else:
            run_preview(helper, password, args.port)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Phone preview could not start: {exc}\n")
    except KeyboardInterrupt:
        print("\nPhone preview cancelled.")


if __name__ == "__main__":
    main()
