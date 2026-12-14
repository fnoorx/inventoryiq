"""Local rehearsal of the real InventoryIQ business composition, before deploying.

``python -m mobile_app.rehearsal`` starts the same path production uses
(``runner.run`` with a ``ProductionJobHandoff`` built in code, business-mode
``compose_business_app`` and the same factory shapes as
``standalone_handoff``), but every external dependency is a safe local one,
chosen here explicitly and never from the environment:

- database: a separate local PostgreSQL database on 127.0.0.1 whose name ends
  in ``_rehearsal`` (created and migrated to Alembic head here); anything else,
  including another DATABASE_URL already in the environment, is refused;
- Sheet: a copied workbook in ``mobile_app/.local/rehearsal/sheet.json``; the
  live Sheet client is patched to raise in this process;
- StockX: a synthetic catalog transport, synthetic Seller View data and the
  preview's synthetic selling reader; the real reader and token paths raise.
  ``--live-reads`` instead uses the preview's read-only catalog and Orca
  Seller View source (GET-only, as the preview does);
- FEED/catalogue: in-memory queues and a fake home PC; ``--feed-offline`` keeps
  the fake PC off;
- push: off unless explicitly enabled for an imported copy over the phone tunnel;
  AWS (boto3) clients: refused except the separately configured catalog reader;
- sign-in: the preview password gate (``.local/preview-password.txt``), with
  a persistent "REHEARSAL — not live" banner on every page.

It is never a writer of production: nothing here can reach the production
database, the live Sheet, StockX writes, SQS or AWS.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import sys
import threading


LOCAL_DIR = Path(__file__).resolve().parent / ".local"
REHEARSAL_DIR = LOCAL_DIR / "rehearsal"
COPIED_SALES = LOCAL_DIR / "copied-sales.json"
DEFAULT_DATABASE_URL = "postgresql+psycopg://inventoryiq:local-development-only@127.0.0.1:5432/inventoryiq_rehearsal"
DEFAULT_PORT = 8766
OWNER = "rehearsal-owner"
BANNER = "REHEARSAL — not live"
BANNER_DETAIL = "Local test data only. Nothing here reaches production, the live Sheet or StockX."
JOBS = ("inventory_daily", "stockx_orders", "repricer_morning", "repricer_evening")
ID_FLOOR = 9_000_000  # rehearsal IDs start at INV-9000001, far from production IDs
_NAME = re.compile(r"[a-z][a-z0-9_]{0,50}_rehearsal", re.ASCII)
# Settings that could point a service at live systems; removed in this process.
LIVE_SETTINGS = (
    "SHEET_ID", "STOCKX_ACCESS_TOKEN", "STOCKX_REFRESH_TOKEN", "STOCKX_CLIENT_ID", "STOCKX_CLIENT_SECRET",
    "STOCKX_API_KEY", "STOCKX_TOKEN_SECRET_ARN", "APPLICATION_SECRET_ARN", "DATABASE_SECRET_ARN",
    "DATABASE_HOST", "DATABASE_NAME", "INVENTORY_DATABASE_PATH", "OPENAI_API_KEY", "DEPLOYMENT_BUCKET",
    "PHONE_FEED_ENABLED", "PHONE_FEED_REQUEST_QUEUE_URL", "PHONE_FEED_RESULT_QUEUE_URL",
    "PHONE_CATALOGUE_REQUEST_QUEUE_URL", "PHONE_CATALOGUE_RESULT_QUEUE_URL", "PHONE_MARKET_REQUEST_QUEUE_URL",
    "PHONE_MARKET_RESULT_QUEUE_URL", "PHONE_PUBLIC_ORIGIN", "PHONE_COGNITO_ISSUER", "PHONE_COGNITO_CLIENT_ID",
    "PHONE_ALLOWED_EMAILS", "PHONE_SESSION_SECRET_ARN", "INVENTORYIQ_HANDOFF_FILE",
)


class RehearsalRefused(RuntimeError):
    """A rehearsal safety rule stopped this action; nothing was changed."""


# --- database ------------------------------------------------------------------

def rehearsal_url(value):
    """Only a local PostgreSQL database on 127.0.0.1 named ``*_rehearsal``."""
    from sqlalchemy import make_url
    try:
        url = make_url(value)
    except Exception:
        raise RehearsalRefused("Use a local PostgreSQL rehearsal database URL.") from None
    if (url.get_backend_name() != "postgresql" or url.host != "127.0.0.1" or url.query
            or not _NAME.fullmatch(url.database or "")):
        raise RehearsalRefused("The rehearsal uses only a PostgreSQL database on 127.0.0.1 whose name "
                               "ends in _rehearsal. Nothing was changed.")
    return url


def url_text(url):
    return url.render_as_string(hide_password=False)


def check_environment(url, environ=None):
    """Refuse when DATABASE_URL already names any other database."""
    from sqlalchemy import make_url
    environ = os.environ if environ is None else environ
    existing = (environ.get("DATABASE_URL") or "").strip()
    if existing:
        try:
            same = url_text(make_url(existing)) == url_text(url)
        except Exception:
            same = False
        if not same:
            raise RehearsalRefused("DATABASE_URL already points at another database. Unset it before the "
                                   "rehearsal; the rehearsal never uses it. Nothing was changed.")


def prepare_environment(url, environ=None):
    """Process settings for the rehearsal: business-mode switches, jobs on,
    push off, live repricing off, and no live service settings."""
    environ = os.environ if environ is None else environ
    check_environment(url, environ)
    for name in LIVE_SETTINGS:
        environ.pop(name, None)
    environ.update({
        "PYTHON_DOTENV_DISABLED": "1", "DATABASE_URL": url_text(url),
        # runner.run's process-selection guards; load_credentials is never called.
        "INVENTORYIQ_RUNTIME": "standalone", "PHONE_APP_ENABLED": "1", "CREDENTIALS_BACKEND": "aws",
        "INVENTORYIQ_JOBS_ENABLED": "1", "INVENTORYIQ_JOBS_SCOPE": "production_prepared",
        "INVENTORYIQ_PUSH_ENABLED": "0", "STOCKX_SYNC_POLL_ENABLED": "1", "REPRICER_SCHEDULE_ENABLED": "1",
        "REPRICER_LIVE_ENABLED": "0", "STOCKX_SYNC_POLL_INTERVAL_MINUTES": "180",
    })


def _admin_engine(url):
    from sqlalchemy import create_engine
    rehearsal_url(url_text(url))
    return create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")


def ensure_database(url, *, reset=False):
    """Create the ``_rehearsal`` database if missing; ``reset`` drops and recreates
    only that database. Returns True when a new empty database was created."""
    from sqlalchemy import text
    name = rehearsal_url(url_text(url)).database
    engine = _admin_engine(url)
    try:
        with engine.connect() as connection:
            exists = connection.execute(text("SELECT 1 FROM pg_database WHERE datname = :name"),
                                        {"name": name}).scalar() == 1
            if reset and exists:
                if not _NAME.fullmatch(name):  # checked again right before the only drop
                    raise RehearsalRefused("Only a _rehearsal database can be reset.")
                connection.exec_driver_sql(f'DROP DATABASE "{name}" WITH (FORCE)')
                exists = False
            if not exists:
                connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
                return True
            return False
    finally:
        engine.dispose()


def migrate(url):
    """Upgrade the rehearsal database to Alembic head (the reviewed revision)."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text
    from mobile_app.production_job_runtime import EXPECTED_REVISION

    rehearsal_url(url_text(url))
    if os.environ.get("DATABASE_URL") != url_text(url):
        raise RehearsalRefused("Prepare the rehearsal environment before migrating.")
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    command.upgrade(config, "head")
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            versions = {row[0] for row in connection.execute(text("SELECT version_num FROM alembic_version"))}
    finally:
        engine.dispose()
    if versions != {EXPECTED_REVISION}:
        raise RehearsalRefused("The rehearsal database is not at the reviewed Alembic head.")


# --- guards: no live Sheet, StockX, AWS or credentials in this process ------------

class RehearsalGuards:
    """Patch every live entry point in this process to raise (or, for the AWS
    database credential hook, to do nothing). ``uninstall`` restores them."""

    MODULES = ("services.sheets", "services.daily_sync", "services.inventory_reconcile", "services.repricer_run",
               "services.stockx_listing_link", "services.stockx_sale_dates", "services.inventory_service",
               "services.stockx_order_sheet_sync", "services.stockx_selling", "services.stockx",
               "services.credentials", "services.database", "utils.sheets_api", "utils.stockx_api",
               "mobile_app.business_purchase_intake", "mobile_app.business_operations",
               "mobile_app.standalone_handoff", "mobile_app.feed_runtime", "mobile_app.market_queue",
               "mobile_app.business")

    def __init__(self, *, allow_aws_services=()):
        self.allow_aws_services = frozenset(allow_aws_services)
        self._patches = []
        self._dotenv = None

    @staticmethod
    def _refuse(name):
        def refused(*_args, **_kwargs):
            raise RehearsalRefused(f"{name} is disabled in the rehearsal: no live Sheet, StockX, AWS "
                                   "or production access.")
        refused.__name__ = f"rehearsal_refused_{name.rsplit('.', 1)[-1]}"
        return refused

    def _set(self, owner, attribute, value):
        self._patches.append((owner, attribute, getattr(owner, attribute)))
        setattr(owner, attribute, value)

    def _everywhere(self, original, replacement):
        for module in list(sys.modules.values()):
            name = getattr(module, "__name__", "") or ""
            if not name.startswith(("services.", "utils.", "mobile_app.")):
                continue
            for attribute, value in list(vars(module).items()):
                if value is original:
                    self._set(module, attribute, replacement)

    def install(self):
        import importlib
        import boto3
        import boto3.session

        self._dotenv = (os.environ.get("PYTHON_DOTENV_DISABLED"),)
        os.environ["PYTHON_DOTENV_DISABLED"] = "1"  # no implicit .env loading on import
        modules = {name: importlib.import_module(name) for name in self.MODULES}
        refused = [
            ("services.sheets", "get_inventory_sheet"), ("utils.sheets_api", "get_sheet"),
            ("utils.sheets_api", "get_client"), ("services.stockx_order_sheet_sync", "get_inventory_sheet"),
            ("mobile_app.business_purchase_intake", "existing_sheet_tabs"),
            ("utils.stockx_api", "refresh_access_token"), ("utils.stockx_api", "ensure_valid_token"),
            ("utils.stockx_api", "get_valid_access_token"), ("utils.stockx_api", "get_access_token"),
            ("utils.stockx_api", "store_tokens"), ("utils.stockx_api", "login"),
            ("services.stockx", "stockx_get"), ("services.stockx", "get_headers"),
            ("services.credentials", "load_credentials"), ("services.credentials", "_read_secret"),
            ("services.credentials", "read_database_credentials"), ("services.credentials", "save_stockx_tokens"),
            ("services.credentials", "load_stockx_tokens"), ("mobile_app.feed_runtime", "_sqs_clients"),
            ("mobile_app.market_queue", "configured_market"), ("mobile_app.business", "start_business_app"),
        ]
        for module_name, attribute in refused:
            original = getattr(modules[module_name], attribute)
            self._everywhere(original, self._refuse(f"{module_name}.{attribute}"))
        # The rehearsal URL has its own local credentials; never read AWS ones.
        database = modules["services.database"]
        self._everywhere(database._supply_aws_credentials_when_configured, lambda _engine: None)
        reader = modules["services.stockx_selling"].StockxSellingReader
        self._set(reader, "__init__", self._refuse("services.stockx_selling.StockxSellingReader"))
        allowed = self.allow_aws_services

        def guarded(original):
            def client(*args, **kwargs):
                service = kwargs.get("service_name", args[1] if original is not plain and len(args) > 1
                                     else args[0] if args else None)
                if service not in allowed:
                    raise RehearsalRefused(f"AWS {service} is disabled in the rehearsal.")
                return original(*args, **kwargs)
            return client

        plain = boto3.client
        self._set(boto3, "client", guarded(plain))
        self._set(boto3.session.Session, "client", guarded(boto3.session.Session.client))
        return self

    def uninstall(self):
        while self._patches:
            owner, attribute, value = self._patches.pop()
            setattr(owner, attribute, value)
        if self._dotenv is not None:
            previous, self._dotenv = self._dotenv[0], None
            if previous is None:
                os.environ.pop("PYTHON_DOTENV_DISABLED", None)
            else:
                os.environ["PYTHON_DOTENV_DISABLED"] = previous


# --- seed --------------------------------------------------------------------------

def _seed_units():
    """Synthetic pairs: (style, name, size, location, date, price, total, status, listing, sale)."""
    from mobile_app.rehearsal_fakes import LISTINGS
    listing = [row[0] for row in LISTINGS]
    return (
        ("ZZ0001-903", "Brand ModelA Sample White", "10", "S1", "10/02/2026", "110.00", None,
         "Inventory", listing[0], None),
        ("ZZ0012-914", "Brand Sample E White", "11", "S3", "10/05/2026", "100.00", None,
         "Inventory", listing[1], None),
        ("ZZ0018-930", "Model D 1 Sample High", "9.5", "STORE4", "09/20/2026", "240.00", None,
         "Consigned", listing[2], None),
        ("Z00001", "SampleCo SampleB Sample White", "9", "SAMPLECO", "10/28/2026", "120.00", None,
         "Inventory", None, None),
        ("ZZ0015-901", "Brand Sample G Gray", "10.5", "S1", "11/10/2026", "160.00", None,
         "Pending", None, None),
        ("ZZ0025-905", "Brand ModelA Low GS", "5Y", "S3", "10/12/2026", "60.00", "63.00",
         "Inventory", None, None),
        ("ZZ0026-903", "Brand Sample F", "10", "S1", "09/02/2026", "150.00", None,
         "Sold", None, ("10/30/2026", "210.00", "StockX", "R-SYN-0001")),
        ("ZZ000XX1", "Sample Model B White Green", "9", "STORE4", "08/15/2026", "95.00", None,
         "Sold", None, ("11/01/2026", "160.00", "Private sale", None)),
    )


def _copied_sales_rows(path):
    rows = json.loads(Path(path).read_text(encoding="utf-8"))
    if (not isinstance(rows, list) or not rows or any(
            not isinstance(row, list) or any(not isinstance(cell, str) for cell in row) for row in rows)):
        raise RehearsalRefused("The copied Sales file must be text rows with a header.")
    return rows


def seed(*, workbook_path, copied_sales=COPIED_SALES):
    """Seed the rehearsal database and copied Sheet once.

    Uses the copied Sales header (and imports any copied rows through the real
    ``backfill_inventory_ids`` path under new rehearsal IDs) plus synthetic
    pairs written with the real Sheet writers. Returns a summary; a second
    run changes nothing.
    """
    from decimal import Decimal
    from sqlalchemy import func, select, text
    from mobile_app.rehearsal_fakes import HOLD_HEADER, OTHER_HEADER, RehearsalWorkbook
    from services.database_tables import inventory_units
    from services.inventory_reconcile import compute_reconcile
    from services.inventory_repository import FieldChange, InventoryRepository, InventoryUnitInput
    from services.inventory_service import backfill_inventory_ids, sync_inventory_unit_to_sheet
    from services.sheet_unit_writer import flush_pending
    from services.sheets import resolve_sheet_columns

    rehearsal_url(os.environ.get("DATABASE_URL", ""))
    repository = InventoryRepository()
    with repository.engine.connect() as connection:
        existing = connection.execute(select(func.count()).select_from(inventory_units)).scalar_one()
    workbook_path = Path(workbook_path)
    if existing:
        if not workbook_path.is_file():
            raise RehearsalRefused("The rehearsal database has units but no copied Sheet; run --reset.")
        return {"seeded": False, "message": "Already seeded; nothing changed. Use --reset to start over."}
    if workbook_path.exists():
        raise RehearsalRefused("A copied Sheet exists for an empty rehearsal database; run --reset.")
    with repository.engine.begin() as connection:
        connection.execute(text(
            "SELECT setval(pg_get_serial_sequence('inventory_id_sequence', 'sequence_number'), :floor, true)"),
            {"floor": ID_FLOOR})
    rows = _copied_sales_rows(copied_sales)
    header = rows[0]
    id_column = resolve_sheet_columns(header, required=("inventory_id",))["inventory_id"] - 1
    copied = [[("" if index == id_column else cell) for index, cell in enumerate(row)]
              for row in rows[1:] if any(cell.strip() for cell in row)]
    book = RehearsalWorkbook.create(
        workbook_path, sales_rows=[header, *copied],
        other_rows=[OTHER_HEADER, ["Synthetic buyer", "08/01/2026", "08/20/2026", "Private", "ZZ0001-903",
                                   "9", "150.00"]],
        hold_rows=[HOLD_HEADER, ["10/20/2026", "Shoes", "Synthetic hold ZZ0012-914 size 11", "100.00", "113.00"]])
    imported = 0
    if copied:
        result = backfill_inventory_ids(sheet=book.sales, repository=repository)
        problems = (result.malformed_ids or result.duplicate_ids or result.failures or result.duplicates_after_write
                    or result.unplaced_units or result.changed_rows)
        if problems:
            raise RehearsalRefused("Some copied Sales rows could not be imported; check the copied file.")
        imported = len(result.assigned)
    created = []
    for style, name, size, location, day, price, total, status, listing, sale in _seed_units():
        unit, _ = repository.create_unit(InventoryUnitInput(
            location=location, purchase_date=day, item_type="Footwear", style_code=style, product_name=name,
            size=size, price_paid=Decimal(price), total_cost=Decimal(total) if total else None))
        synced = sync_inventory_unit_to_sheet(unit, sheet=book.sales, repository=repository)
        if not synced.sheet_synced:
            raise RehearsalRefused(f"Seeding could not mirror {unit.inventory_id} to the copied Sheet.")
        changes = [FieldChange("status", "Pending", status)] if status != "Pending" else []
        if sale is not None:
            sale_date, payout, platform, order = sale
            changes += [FieldChange("sale_date", None, sale_date), FieldChange("payout", None, Decimal(payout)),
                        FieldChange("platform", None, platform)]
            if order:
                changes.append(FieldChange("order_number", None, order))
        if changes:
            repository.apply_field_changes({unit.inventory_id: changes}, source="rehearsal_seed",
                                           mark_sheet_pending=True)
        if listing:
            repository.apply_field_changes({unit.inventory_id: [FieldChange("stockx_listing_id", None, listing)]},
                                           source="rehearsal_seed")
        created.append(unit.inventory_id)
    flush_pending(book.sales, repository)
    units = {unit.inventory_id: unit for unit in repository.list_units()}
    pending = sorted(i for i, unit in units.items() if unit.sheet_sync_status != "synced")
    _, changes = compute_reconcile(book.sales.get_all_values(), units)
    return {"seeded": True, "synthetic_ids": created, "imported_from_copy": imported,
            "pending_sheet_ids": pending, "reconcile_differences": sorted(changes)}


# --- the rehearsal world: fakes wired into the business service shapes -----------

class RehearsalWorld:
    """The rehearsal's local stand-ins, wired into the shapes production uses."""

    def __init__(self, *, workbook, feed_offline=False, live_reads=False, live_catalog=False, chrome_extension_id=None):
        if chrome_extension_id and (not live_catalog or live_reads):
            raise RehearsalRefused("The Chrome reader requires live catalog mode without Orca live reads.")
        self.chrome_browser = None
        if chrome_extension_id is not None:
            from mobile_app.stockx_extension_bridge import ExtensionStockxBrowser
            self.chrome_browser = ExtensionStockxBrowser(extension_id=chrome_extension_id)
            self.chrome_browser.open()
        from mobile_app.rehearsal_fakes import FakePcWorkers, FakeQueues, FakeFeedSnapshot, SharedFakeSelling
        self.workbook = workbook
        self.live_reads = live_reads is True
        self.live_catalog = live_catalog is True
        self.selling = SharedFakeSelling()
        self.queues = FakeQueues()
        self.feed_snapshot = FakeFeedSnapshot()
        self.pc = None if feed_offline else FakePcWorkers(self.queues, self.feed_snapshot)

    def sheet(self):
        return self.workbook.sales

    def tabs(self):
        return self.workbook.tabs()

    @staticmethod
    def no_token_check():
        return None  # no StockX token exists in the rehearsal

    @staticmethod
    def legacy_repricer(*_args, **_kwargs):
        raise RehearsalRefused("The legacy repricer runner is not used in the rehearsal.")

    def daily_sync(self):
        from services.daily_sync import run_daily_sync
        from services.inventory_repository import InventoryRepository
        from services.stockx_listing_link import LISTING_REQUEST_BUDGET
        return run_daily_sync(sheet=self.sheet(), repository=InventoryRepository(),
                              listing_reader=self.selling(LISTING_REQUEST_BUDGET))

    def order_sync(self):
        from services.inventory_repository import InventoryRepository
        from services.processed_order_repository import ProcessedOrderRepository
        from services.stockx_order_sheet_sync import sync_stockx_payout_ready_orders
        # No synthetic payout-ready orders: the real sync runs and finds nothing new.
        return sync_stockx_payout_ready_orders(
            sheet=self.sheet(), orders=[], inventory_repository=InventoryRepository(),
            processed_order_repository=ProcessedOrderRepository(), listing_reader=self.selling(50))

    def job_services(self):
        from mobile_app.production_job_callbacks import BusinessJobServices
        return BusinessJobServices(self.no_token_check, self.daily_sync, self.order_sync, self.legacy_repricer)

    def operation_services(self):
        from mobile_app.business_operations import OperationServices
        from services.inventory_reconcile import compute_reconcile, reconcile_sheet_to_db
        from services.inventory_repository import InventoryRepository
        from services.inventory_service import retry_inventory_sheet_sync
        from services.stockx_listing_link import (
            LISTING_REQUEST_BUDGET, link_listing_manually, link_stockx_listings,
        )
        return OperationServices(
            ensure_valid_token=self.no_token_check, daily_sync=self.daily_sync, order_sync=self.order_sync,
            retry_sheet=retry_inventory_sheet_sync, reconcile=reconcile_sheet_to_db,
            compute_reconcile=compute_reconcile, link_listings=link_stockx_listings,
            link_manually=link_listing_manually, repository_factory=InventoryRepository,
            sheet_factory=self.sheet, reader_factory=self.selling, listing_budget=LISTING_REQUEST_BUDGET)

    def factories(self, *, live_repricing_approved):
        """The keyword arguments ``standalone_handoff.main`` passes to runner.run."""
        from mobile_app.business_operations import BusinessOperations
        from mobile_app.business_purchase_intake import BusinessPurchaseIntake
        from mobile_app.catalogue_runtime import configured_catalogue_bridge
        from mobile_app.rehearsal_fakes import (
            CATALOGUE_REQUEST_URL, CATALOGUE_RESULT_URL, FEED_REQUEST_URL, FEED_RESULT_URL,
        )
        from mobile_app.source_activity import prepared_shared_source_history
        from mobile_app.standalone_handoff import business_repricer_factories
        from mobile_app.feed_runtime import configured_feed_trigger

        repricer_app_factory, app_repricer_factory = business_repricer_factories(
            live_repricing_approved=live_repricing_approved, reader_factory=self.selling,
            sheet_factory=self.sheet)
        queues = lambda: self.queues
        feed = {"PHONE_FEED_REQUEST_QUEUE_URL": FEED_REQUEST_URL, "PHONE_FEED_RESULT_QUEUE_URL": FEED_RESULT_URL}
        catalogue = {"PHONE_CATALOGUE_REQUEST_QUEUE_URL": CATALOGUE_REQUEST_URL,
                     "PHONE_CATALOGUE_RESULT_QUEUE_URL": CATALOGUE_RESULT_URL}
        return {
            "repricer_app_factory": repricer_app_factory, "app_repricer_factory": app_repricer_factory,
            "activity_review": True,
            "business_operations_factory": lambda engine: BusinessOperations(
                engine=engine, services=self.operation_services()),
            "source_history_factory": prepared_shared_source_history,
            "feed_trigger_factory": lambda engine: configured_feed_trigger(
                engine, environment=feed, client_factory=queues),
            "catalogue_bridge_factory": lambda engine: configured_catalogue_bridge(
                engine, environment=catalogue, client_factory=queues),
            "business_purchase_intake_factory": lambda engine: BusinessPurchaseIntake(
                engine=engine, sheet_factory=self.sheet, tab_reader=self.tabs),
        }

    def catalogs_and_market(self):
        from mobile_app.market import StockxSellerMarket
        if self.live_reads:
            # The preview's read-only sources: GET-only catalog and Orca Seller View.
            from mobile_app.catalog import StockxCatalog
            from mobile_app.market_search import StockxStyleCatalog
            from mobile_app.stockx_browser import OrcaStockxBrowser
            return StockxCatalog(), StockxStyleCatalog(), lambda: StockxSellerMarket(OrcaStockxBrowser())
        if self.live_catalog:
            from mobile_app.catalog import StockxCatalog
            from mobile_app.market_search import StockxStyleCatalog

            if self.chrome_browser is not None:
                return StockxCatalog(), StockxStyleCatalog(), lambda: StockxSellerMarket(self.chrome_browser)

            class CatalogOnlyBrowser:
                def read(self, _product, _scope):
                    from services.stockx_market_history import MarketHistoryError
                    raise MarketHistoryError("Open the InventoryIQ reader in Chrome's test profile for seller market data. The catalog match is real.")

                def close(self):
                    pass

            return StockxCatalog(), StockxStyleCatalog(), lambda: StockxSellerMarket(CatalogOnlyBrowser())
        from mobile_app.rehearsal_fakes import FakeSellerBrowser, synthetic_catalogs
        catalog, style = synthetic_catalogs()
        return catalog, style, lambda: StockxSellerMarket(FakeSellerBrowser())

    def close(self):
        if self.pc is not None:
            self.pc.close()
        if self.chrome_browser is not None:
            self.chrome_browser.close()


def build_handoff(*, live_repricing_approved=False):
    from mobile_app.production_business_runtime import ProductionJobHandoff
    # The rehearsal is not a production writer, so there is no old owner to stop.
    return ProductionJobHandoff(
        old_owner_stopped=True, order_poll_policy_reviewed=True,
        previous_order_poll_at=datetime.now(timezone.utc), jobs_to_start=frozenset(JOBS),
        live_repricing_approved=live_repricing_approved is True, purchase_intake_approved=True)


# --- sign-in, origin and banner ------------------------------------------------------

class OriginHolder:
    def __init__(self, phone):
        self.phone, self.port, self.public_url = phone, None, None


class RehearsalOrigin:
    """Loopback-only WSGI front.

    Loopback mode serves ``http://127.0.0.1:<port>`` to this computer only and
    treats it as the app's trusted origin (it never leaves the machine), like
    production's CanonicalOrigin. Phone mode trusts only cloudflared's
    X-Forwarded-Proto, as the preview does.
    """

    def __init__(self, app, holder):
        self.app, self.holder = app, holder

    @staticmethod
    def _reject(start_response, message):
        body = message.encode("utf-8")
        start_response("403 Forbidden", [("Content-Type", "text/plain; charset=utf-8"),
                                         ("Content-Length", str(len(body)))])
        return [body]

    def __call__(self, environ, start_response):
        if environ.get("REMOTE_ADDR") not in {"127.0.0.1", "::1"}:
            return self._reject(start_response, "The rehearsal accepts loopback connections only.")
        proto = environ.get("HTTP_X_FORWARDED_PROTO")
        for key in [key for key in environ if key.startswith("HTTP_X_FORWARDED_") or key == "HTTP_FORWARDED"]:
            del environ[key]
        if self.holder.phone:
            public = self.holder.public_url
            if not public or environ.get("HTTP_HOST") != public.removeprefix("https://"):
                return self._reject(start_response, "Open the rehearsal's trycloudflare link.")
            environ["wsgi.url_scheme"] = "https" if proto == "https" else "http"
        else:
            host = f"127.0.0.1:{self.holder.port}"
            if environ.get("HTTP_HOST") != host:
                return self._reject(start_response, f"Open http://{host}/ on this computer.")
            environ["wsgi.url_scheme"] = "https"
            if environ.get("HTTP_ORIGIN") == f"http://{host}":
                environ["HTTP_ORIGIN"] = f"https://{host}"
        return self.app(environ, start_response)


def protect_rehearsal(app, *, password, holder):
    """The preview password gate (installed before serving), a rehearsal owner
    session for the business routes, sign-out, and the banner on every page."""
    import time
    from flask import jsonify, redirect, request, session
    from markupsafe import escape
    from mobile_app.preview_auth import SESSION_SECONDS, protect_preview

    protect_preview(app, password)
    if holder.phone:
        app.config.update(SESSION_COOKIE_NAME="__Host-inventoryiq-rehearsal")
    else:
        # Plain-HTTP loopback: browsers drop Secure cookies there.
        app.config.update(SESSION_COOKIE_NAME="inventoryiq-rehearsal", SESSION_COOKIE_SECURE=False)

    @app.before_request
    def rehearsal_owner():
        # Runs only after the password gate allowed the request.
        if request.path in {"/preview-login", "/signed-out", "/healthz"}:
            return None
        authenticated_at = session.get("authenticated_at")
        if isinstance(authenticated_at, (int, float)) and 0 <= time.time() - authenticated_at < SESSION_SECONDS:
            until = int(authenticated_at) + SESSION_SECONDS
            if session.get("business_user") != OWNER or session.get("business_until") != until:
                session["business_user"], session["business_until"] = OWNER, until
        # Same page gating as production's business sign-in.
        intake = app.extensions.get("business_purchase_intake") is True
        if request.path in {"/", "/inventory"} and not intake:
            return redirect("/stock")
        if request.path.startswith("/api/intake/") and not intake:
            return jsonify(error="Business purchases are disabled until live intake is separately approved."), 403
        return None

    @app.get("/healthz")
    def rehearsal_health():
        return jsonify(status="ok", mode="business_readonly", rehearsal=True)

    @app.get("/signed-out")
    def rehearsal_signed_out():
        return ("<!doctype html><title>Signed out</title><body><p>Signed out of the rehearsal.</p>"
                "<p><a href='/preview-login'>Sign in again</a></p></body>")

    @app.post("/logout")
    def rehearsal_logout():
        origin = app.extensions.get("business_auth_origin")
        if (not origin or request.headers.get("Origin") != origin or request.headers.get("X-Scan-Request") != "1"
                or request.headers.get("Sec-Fetch-Site") == "cross-site"):
            return jsonify(error="Sign out from Settings."), 403
        session.clear()
        return jsonify(signed_out=True)

    detail = getattr(holder, "copy_notice", BANNER_DETAIL)
    banner = (f'<div class="rehearsal-banner" role="status"><strong>{escape(BANNER)}</strong> '
              f'<span>{escape(detail)}</span></div>')

    @app.after_request
    def rehearsal_banner(response):
        if response.status_code == 200 and response.mimetype == "text/html":
            response.direct_passthrough = False
            page = response.get_data(as_text=True)
            page = re.sub(r"<title>", "<title>REHEARSAL · ", page, count=1)
            page, count = re.subn(r"(<body[^>]*>)", lambda match: match.group(1) + banner, page, count=1)
            if not count:
                page = banner + page
            response.set_data(page)
        return response

    app.wsgi_app = RehearsalOrigin(app.wsgi_app, holder)


# --- start (runner.run's start_business_app_fn) ---------------------------------------

class RehearsalStarter:
    """Replaces ``start_business_app`` for ``runner.run``: same business
    composition, local engine and fakes, password gate, loopback listener."""

    def __init__(self, *, url, world, password, port=DEFAULT_PORT, phone=False, run_job=None, live_repricing=False,
                 workflows=False, copy_notice=None):
        self.url, self.world, self.password = rehearsal_url(url_text(url)), world, password
        self.port, self.holder = port, OriginHolder(phone)
        if copy_notice is not None:
            self.holder.copy_notice = copy_notice
        self.run_job, self.live_repricing = run_job, live_repricing
        self.runtime = None
        self.ready = threading.Event()
        self.job_outcome = None
        self.workflows = workflows is True

    def bind_public_url(self, url):
        """Phone mode: the app's trusted origin is the tunnel's https URL."""
        self.holder.public_url = url
        if self.runtime is not None:
            self.runtime.app.extensions["business_auth_origin"] = url

    def local_url(self):
        return f"http://127.0.0.1:{self.holder.port}/"

    def __call__(self, **options):
        from waitress import create_server
        from mobile_app.business import BusinessServer, compose_business_app
        from mobile_app.rehearsal_fakes import fake_brand, fake_launch
        from services.database import create_engine_for_url

        rehearsal_url(os.environ.get("DATABASE_URL", ""))
        engine = create_engine_for_url(url_text(self.url))
        if url_text(engine.url) != url_text(self.url):
            engine.dispose()
            raise RehearsalRefused("The rehearsal engine does not match the rehearsal database.")
        composition = None
        try:
            if self.workflows:
                from mobile_app.rehearsal_workflows import build_rehearsal_workflows
                options["rehearsal_workflows_factory"] = lambda shared: build_rehearsal_workflows(
                    shared, self.world.workbook, reader_factory=self.world.selling)
            catalog, style_catalog, market_factory = self.world.catalogs_and_market()
            if self.world.live_catalog or self.world.live_reads:
                from mobile_app.catalog import catalog_env_path, preview_headers
                from mobile_app.live_prices import CopiedStockxLivePrices
                options["live_prices"] = CopiedStockxLivePrices(
                    headers=lambda: preview_headers(catalog_env_path()))
            composition = compose_business_app(
                engine, catalog=catalog, style_catalog=style_catalog, market_factory=market_factory,
                launch_runner=fake_launch, brand_runner=fake_brand, feed_reader=self.world.feed_snapshot, **options)
            app = composition.app
            protect_rehearsal(app, password=self.password, holder=self.holder)
            server = create_server(app, host="127.0.0.1", port=self.port, threads=6,
                                   max_request_body_size=4 * 1024 * 1024, expose_tracebacks=False,
                                   clear_untrusted_proxy_headers=False)
            self.holder.port = server.effective_port
            if not self.holder.phone:
                app.extensions["business_auth_origin"] = f"https://127.0.0.1:{self.holder.port}"
            elif self.holder.public_url:
                app.extensions["business_auth_origin"] = self.holder.public_url
            runtime = BusinessServer(server, engine, composition.source_scans, composition.market,
                                     composition.operations, composition.feed_trigger, composition.catalogue_bridge)
        except Exception:
            if composition is not None:
                composition.close()
            engine.dispose()
            raise
        runtime.app = app
        self.runtime = runtime
        if self.world.pc is not None:
            self.world.pc.start()
        self.ready.set()
        if self.run_job:
            threading.Thread(target=self._run_job_soon, name="rehearsal-run-job", daemon=True).start()
        return runtime

    def _run_job_soon(self):
        import time
        time.sleep(2)  # let the job owner start first
        try:
            self.job_outcome = run_job_now(self.runtime.engine, self.run_job, self.world,
                                           live_repricing=self.live_repricing)
            print(f"Ran {self.run_job}: {self.job_outcome}", flush=True)
        except Exception as exc:
            self.job_outcome = f"failed ({type(exc).__name__})"
            print(f"Could not run {self.run_job} ({type(exc).__name__}).", flush=True)


def run_job_now(engine, job, world, *, live_repricing=False):
    """Run one scheduled job's slot now through the same callbacks, claim and
    Activity outcome as the scheduler. Daily jobs use today's Toronto slot, so
    a slot that already ran today is not run twice."""
    from mobile_app.job_scheduler import JobScheduler, JobSlot, TORONTO
    from mobile_app.production_job_callbacks import prepared_business_callbacks
    from services.app_job_runs import JobRunStore

    if job not in JOBS:
        raise RehearsalRefused("Choose one of the rehearsal's scheduled jobs.")
    factories = world.factories(live_repricing_approved=live_repricing)
    plan = prepared_business_callbacks(
        services=world.job_services(), environment=dict(os.environ), enabled=True, previous_owner_stopped=True,
        order_poll_policy_reviewed=True, requested_jobs=frozenset({job}),
        app_repricer=factories["app_repricer_factory"](engine))
    now = datetime.now(timezone.utc).replace(microsecond=0)
    slot_id = (f"{job}:{now.isoformat()}" if job == "stockx_orders"
               else f"{job}:{now.astimezone(TORONTO).date().isoformat()}")
    store = JobRunStore(engine)
    scheduler = JobScheduler(plan.callbacks, claim_slot=store.claim_slot, outcome_sink=store.finish,
                             enabled_jobs={job}, slot_provider=lambda _now, **_: (JobSlot(job, slot_id, now),))
    outcomes = scheduler.tick(now)
    if not outcomes:
        return f"{slot_id} already ran; see Activity."
    outcome = outcomes[0]
    return f"{outcome.status}: {outcome.summary or ''}".strip()


# --- orchestration ------------------------------------------------------------------

def prepare(database_url=DEFAULT_DATABASE_URL, *, reset=False, seed_data=False, rehearsal_dir=REHEARSAL_DIR,
            copied_sales=COPIED_SALES, live_reads=False, live_catalog=False):
    """Validate, set the process environment, install guards, create/migrate the
    database and optionally seed it. Returns (url, guards, workbook, summary)."""
    url = rehearsal_url(database_url)
    prepare_environment(url)
    guards = RehearsalGuards(allow_aws_services={"secretsmanager"} if live_reads or live_catalog else ()).install()
    try:
        rehearsal_dir = Path(rehearsal_dir)
        workbook_path = rehearsal_dir / "sheet.json"
        if reset:
            ensure_database(url, reset=True)
            if workbook_path.exists():
                # Never delete: keep the old copy beside the new one.
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                workbook_path.rename(rehearsal_dir / f"sheet-before-reset-{stamp}.json")
        else:
            ensure_database(url)
        migrate(url)
        summary = seed(workbook_path=workbook_path, copied_sales=copied_sales) if seed_data or reset else None
        if not workbook_path.is_file():
            raise RehearsalRefused("The rehearsal has no copied Sheet yet. Run it once with --seed.")
        from mobile_app.rehearsal_fakes import RehearsalWorkbook
        return url, guards, RehearsalWorkbook(workbook_path), summary
    except Exception:
        guards.uninstall()
        raise


def validate_imported_copy(directory, url):
    """Refuse a missing/replaced DB rather than silently recreating a copy."""
    from sqlalchemy import create_engine, text
    from mobile_app.production_job_runtime import EXPECTED_REVISION
    directory, url = Path(directory), rehearsal_url(url_text(url))
    manifest = json.loads((directory / "copy-manifest.json").read_text(encoding="utf-8"))
    copy_id, digest = manifest.get("copy_id"), manifest.get("source_sha256")
    if (manifest.get("database_name") != url.database or not isinstance(copy_id, str)
            or not re.fullmatch(r"[0-9a-f]{32}", copy_id) or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise RehearsalRefused("The imported copy manifest is invalid or belongs to another database.")
    import hashlib
    if hashlib.sha256((directory / "source.json.gz").read_bytes()).hexdigest() != digest:
        raise RehearsalRefused("The retained source archive checksum changed.")
    admin = _admin_engine(url)
    try:
        with admin.connect() as connection:
            if not connection.execute(text("SELECT 1 FROM pg_database WHERE datname=:name"),
                                      {"name": url.database}).scalar():
                raise RehearsalRefused("The imported copy database is missing. Nothing was recreated.")
    finally:
        admin.dispose()
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            detail = connection.execute(text("SELECT detail FROM activity_events WHERE event_key=:key"),
                                        {"key": "rehearsal.copy:" + copy_id}).scalar_one_or_none()
            if (revision != EXPECTED_REVISION or not detail or json.loads(detail) != {
                    "copy_id": copy_id, "source_sha256": digest}):
                raise RehearsalRefused("This database is not the verified imported copy.")
    finally:
        engine.dispose()
    return manifest


def copied_push_options(directory, url):
    """Prepare copy-specific push settings without sending or reading AWS secrets."""
    from mobile_app.local_push import _key_pair
    from mobile_app.push_subscriptions import PushConfig
    from mobile_app.registered_push_runtime import RegisteredDevicePushRuntime
    from mobile_app.web_push import WebPushSender

    directory = Path(directory)
    try:
        contact = (LOCAL_DIR / "push-contact.txt").read_text(encoding="utf-8").strip()
    except OSError:
        raise RehearsalRefused("Local push contact is missing; add .local/push-contact.txt first.") from None
    private, public = _key_pair(directory)
    config = PushConfig(enabled=True, public_key=public)
    sender = WebPushSender(enabled=True, private_key=private, contact=contact)
    expected_url = url_text(rehearsal_url(url_text(url)))

    def create(runtime):
        if url_text(runtime.engine.url) != expected_url:
            raise RehearsalRefused("The alert dispatcher must use the verified copy database.")
        return RegisteredDevicePushRuntime(engine=runtime.engine, sender=sender,
                                           previous_dispatcher_stopped=True)

    return {"push_config": config, "create_push_runtime_fn": create}


def serve(stop_event, starter, world, *, live_repricing=False, push_options=None):
    """Run the real runner with the rehearsal's handoff, services and factories."""
    from mobile_app import runner
    try:
        runner.run(stop_event, load_credentials_fn=lambda: None, start_business_app_fn=starter,
                   production_handoff=build_handoff(live_repricing_approved=live_repricing),
                   production_services=world.job_services(),
                   **(push_options or {}),
                   **world.factories(live_repricing_approved=live_repricing))
    finally:
        world.close()


def _print_seed(summary):
    if summary is None:
        return
    if not summary["seeded"]:
        print(summary["message"], flush=True)
        return
    print(f"Seeded {len(summary['synthetic_ids'])} synthetic pairs "
          f"({summary['synthetic_ids'][0]}–{summary['synthetic_ids'][-1]}); "
          f"{summary['imported_from_copy']} rows imported from the copied Sales file.", flush=True)
    if summary["pending_sheet_ids"] or summary["reconcile_differences"]:
        print(f"Check: pending Sheet sync {summary['pending_sheet_ids']}, "
              f"reconcile differences {summary['reconcile_differences']}.", flush=True)


def main(argv=None):
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    parser = argparse.ArgumentParser(description="Local InventoryIQ rehearsal (no production data writes).")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--phone", action="store_true", help="Open a password-protected Cloudflare quick tunnel")
    parser.add_argument("--seed", action="store_true", help="Seed the rehearsal database once")
    parser.add_argument("--reset", action="store_true", help="Drop/recreate only the _rehearsal database, then seed")
    parser.add_argument("--feed-offline", action="store_true", help="Keep the fake home PC off")
    parser.add_argument("--run-job", choices=JOBS, help="Run one scheduled job's slot now")
    parser.add_argument("--live-reads", action="store_true",
                        help="Use the preview's read-only StockX catalog and Orca Seller View instead of synthetic data")
    parser.add_argument("--live-catalog", action="store_true",
                        help="Use real GET-only StockX catalog lookup; inventory and price writers remain isolated")
    parser.add_argument("--chrome-extension-id", help="Use the installed Chrome test profile reader for Seller View")
    parser.add_argument("--approve-active-schedule", action="store_true",
                        help="Let scheduled Active repricing run against the synthetic StockX account")
    parser.add_argument("--database-url", default=DEFAULT_DATABASE_URL, help=argparse.SUPPRESS)
    parser.add_argument("--directory", help="A separately imported local copy under .local/copies")
    parser.add_argument("--workflows", action="store_true", help="Enable reviewed workflows on this local PostgreSQL copy")
    parser.add_argument("--scheduled-jobs", action="store_true", help="Allow fake scheduled jobs on an imported copy (off by default)")
    parser.add_argument("--push-alerts", action="store_true", help="Enable registered-device alerts on a protected imported copy")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("Port must be between 0 and 65535.")
    if args.push_alerts and (not args.directory or not args.phone or args.scheduled_jobs
                             or args.run_job or args.approve_active_schedule):
        parser.error("--push-alerts requires --directory and --phone, with scheduled jobs off.")
    if args.chrome_extension_id is not None:
        from mobile_app.stockx_extension_bridge import extension_origin
        from services.stockx_market_history import MarketHistoryError
        try:
            extension_origin(args.chrome_extension_id)
        except MarketHistoryError as exc:
            parser.error(str(exc))
        if args.live_reads or not (args.live_catalog or args.directory):
            parser.error("--chrome-extension-id requires --live-catalog or --directory, without --live-reads.")
    stop_event = threading.Event()
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: stop_event.set())
    guards = world = copy_lock = None
    try:
        from mobile_app.preview import ensure_cloudflared, load_password, preview_owner_lock
        rehearsal_dir = REHEARSAL_DIR
        if args.directory:
            # Recognize real boxes without enabling seller or price writers.
            args.live_catalog = True
            supplied = Path(args.directory).absolute()
            rehearsal_dir = supplied.resolve()
            root = LOCAL_DIR / "copies"
            if (supplied != rehearsal_dir or rehearsal_dir.parent != root.resolve()
                    or not rehearsal_dir.is_dir() or args.reset or args.seed or args.live_reads):
                raise RehearsalRefused("Use a separately imported copy directory without seed, reset or live reads.")
            validate_imported_copy(rehearsal_dir, rehearsal_url(args.database_url))
            lock_context = preview_owner_lock(rehearsal_dir / "preview-owner.lock")
            lock_context.__enter__()
            copy_lock = lock_context
        helper = ensure_cloudflared() if args.phone else None
        password = load_password(rehearsal_dir if args.directory else LOCAL_DIR)
        url, guards, workbook, summary = prepare(args.database_url, reset=args.reset, seed_data=args.seed,
                                                 rehearsal_dir=rehearsal_dir, live_reads=args.live_reads,
                                                 live_catalog=args.live_catalog)
        if args.directory and not args.scheduled_jobs:
            os.environ["INVENTORYIQ_JOBS_ENABLED"] = "0"
        push_options = None
        if args.push_alerts:
            push_options = copied_push_options(rehearsal_dir, url)
            os.environ["INVENTORYIQ_PUSH_ENABLED"] = "1"
            os.environ["INVENTORYIQ_PUSH_SCOPE"] = "production_prepared"
        _print_seed(summary)
        world = RehearsalWorld(workbook=workbook, feed_offline=args.feed_offline, live_reads=args.live_reads,
                               live_catalog=args.live_catalog, chrome_extension_id=args.chrome_extension_id)
        starter = RehearsalStarter(url=url, world=world, password=password, port=args.port, phone=args.phone,
                                   run_job=args.run_job, live_repricing=args.approve_active_schedule,
                                   workflows=args.workflows, copy_notice=(
                                       ("Copy of your data. Changes stay here; StockX is read-only."
                                        if args.live_catalog else "Copy of your data. Changes stay here; StockX and PC are simulated.")
                                       if args.directory else None))
        failure = []

        def serve_thread():
            try:
                serve(stop_event, starter, world, live_repricing=args.approve_active_schedule,
                      push_options=push_options)
            except BaseException as exc:  # reported on the main thread
                failure.append(exc)
                stop_event.set()

        thread = threading.Thread(target=serve_thread, name="rehearsal-runner")
        thread.start()
        while not starter.ready.wait(0.3):
            if stop_event.is_set():
                break
        if starter.ready.is_set():
            print(BANNER + ". " + ("Catalog lookup is live and read-only; inventory and price writes stay isolated."
                                    if args.live_catalog else BANNER_DETAIL), flush=True)
            print(f"Password file: {rehearsal_dir / 'preview-password.txt' if args.directory else LOCAL_DIR / 'preview-password.txt'} (never printed).", flush=True)
            from mobile_app.rehearsal_fakes import SYNTHETIC_GTINS
            if not args.live_catalog:
                print("Synthetic barcodes for manual entry: " + ", ".join(
                    f"{key} {gtin}" for key, gtin in SYNTHETIC_GTINS.items()), flush=True)
            if args.feed_offline:
                print("Fake home PC is OFF: FEED scans show 'Scan not started'.", flush=True)
            if args.phone:
                run_tunnel(helper, starter, stop_event)
            else:
                print(f"Open on this computer: {starter.local_url()}", flush=True)
                print("Ctrl+C stops the rehearsal.", flush=True)
                while not stop_event.wait(0.5):
                    pass
        stop_event.set()
        thread.join(timeout=30)
        if failure:
            raise failure[0]
    except KeyboardInterrupt:
        stop_event.set()
    except (RehearsalRefused, ValueError, RuntimeError, OSError) as exc:
        stop_event.set()
        parser.exit(1, f"Rehearsal stopped: {exc}\n")
    finally:
        if world is not None:
            world.close()
        if guards is not None:
            guards.uninstall()
        if copy_lock is not None:
            copy_lock.__exit__(None, None, None)
    print("Rehearsal stopped.", flush=True)


def run_tunnel(helper, starter, stop_event):
    """The preview's verified cloudflared quick tunnel, until stop_event."""
    import queue
    import subprocess
    from mobile_app.preview import preview_url, protected_tunnel_command

    tunnel = subprocess.Popen(
        protected_tunnel_command(helper, starter.holder.port), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    job = _end_with_this_process(tunnel)
    lines = queue.Queue()

    def read_output():
        try:
            for line in tunnel.stdout:
                lines.put(line)
        finally:
            lines.put(None)

    threading.Thread(target=read_output, name="rehearsal-tunnel-output", daemon=True).start()
    found = None
    try:
        while not stop_event.is_set():
            try:
                line = lines.get(timeout=0.3)
            except queue.Empty:
                if tunnel.poll() is not None:
                    break
                continue
            if line is None:
                break
            candidate = preview_url(line)
            if candidate and found is None:
                found = candidate
                starter.bind_public_url(found)
                print("Open on iPhone or Mac (password-protected):", flush=True)
                print(found, flush=True)
            if "Registered tunnel connection" in line:
                print("Tunnel connected.", flush=True)
            elif "ERR" in line:
                print("Cloudflare reported a connection error; waiting for reconnect.", flush=True)
        if not stop_event.is_set():
            print(f"Tunnel exited (code {tunnel.poll()}); stopping the rehearsal.", flush=True)
    finally:
        stop_event.set()
        if tunnel.poll() is None:
            tunnel.terminate()
            try:
                tunnel.wait(timeout=10)
            except subprocess.TimeoutExpired:
                tunnel.kill()
                tunnel.wait(timeout=5)
        if job is not None:
            import ctypes
            from ctypes import wintypes
            ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(job))


def _end_with_this_process(process):
    """Windows: put the tunnel in a job object that ends it if this process is
    killed without a clean shutdown (for example a stopped background task).
    Best effort; returns the job handle or None."""
    handle = getattr(process, "_handle", None)
    if os.name != "nt" or handle is None:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", ctypes.c_uint64 * 6),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        limits = Extended()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if (not kernel32.SetInformationJobObject(wintypes.HANDLE(job), 9, ctypes.byref(limits),
                                                 ctypes.sizeof(limits))
                or not kernel32.AssignProcessToJobObject(wintypes.HANDLE(job), wintypes.HANDLE(int(handle)))):
            kernel32.CloseHandle(wintypes.HANDLE(job))
            return None
        return job
    except Exception:
        return None


if __name__ == "__main__":
    main()
