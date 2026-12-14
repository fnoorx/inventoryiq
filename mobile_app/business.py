"""Disabled-by-default read-only web service inside the existing AWS bot process."""
import json
import os
import threading


class BusinessServer:
    def __init__(self, server, engine, source_scans=None, market=None, operations=None, feed_trigger=None,
                 catalogue_bridge=None):
        self.server, self.engine, self.source_scans = server, engine, source_scans
        self.market = market
        self.feed_trigger = feed_trigger  # the runner starts/stops its result poller
        self.catalogue_bridge = catalogue_bridge  # likewise
        self.operations = operations
        self.thread = threading.Thread(target=server.run, name="phone-inventory", daemon=True)
        self._listener_stopped = False
        self._disposed = False
        self.thread.start()

    def close(self):
        if self._disposed:
            return
        if not self._listener_stopped:
            self.server.task_dispatcher.shutdown()
            def close_connections():
                self.server.close()
                self.server.asyncore.close_all(map=self.server._map)
            # Close on Waitress's I/O thread and wake its select loop. Closing only
            # the listener leaves idle keep-alive sockets (and the thread) alive.
            if self.thread.is_alive() and hasattr(self.server, "trigger"):
                self.server.trigger.pull_trigger(close_connections)
            else:
                close_connections()
            self.thread.join(timeout=5)
            if self.thread.is_alive():
                raise RuntimeError("Phone server did not stop within five seconds.")
            self._listener_stopped = True
        if self.operations is not None:
            self.operations.close()
        if self.source_scans is not None:
            self.source_scans.close()
        if self.market is not None:
            self.market.close()
        self.engine.dispose()
        self._disposed = True


def _read_phone_stockx_tokens(secret_id):
    """Bound a cold catalog request without changing the bot's credential path."""
    import boto3
    from botocore.config import Config

    client = boto3.client("secretsmanager", region_name=os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or "ca-central-1",
                          config=Config(connect_timeout=2, read_timeout=4,
                                        retries={"total_max_attempts": 1}))
    response = client.get_secret_value(SecretId=secret_id)
    return json.loads(response["SecretString"])


def business_headers(_env_path=None, *, token_reader=None):
    """Read the existing AWS-owned access token without refreshing/exporting it."""
    from mobile_app.catalog import CatalogError
    key = os.getenv("STOCKX_API_KEY", "").strip()
    secret_id = os.getenv("STOCKX_TOKEN_SECRET_ARN", "").strip()
    if not key or not secret_id:
        raise CatalogError("Business StockX catalog access is not configured.")
    try:
        tokens = (token_reader or _read_phone_stockx_tokens)(secret_id)
        access = tokens.get("access_token") if isinstance(tokens, dict) else None
        if not isinstance(access, str) or not access.strip():
            raise ValueError
    except Exception:
        raise CatalogError("The AWS-owned StockX catalog token could not be read. No token was refreshed.") from None
    return {"x-api-key": key, "Authorization": f"Bearer {access}"}


class BusinessComposition:
    """The business web app plus the optional resources it owns (not the engine)."""

    def __init__(self, app, *, source_scans, market, operations, feed_trigger, catalogue_bridge):
        self.app, self.source_scans, self.market = app, source_scans, market
        self.operations, self.feed_trigger, self.catalogue_bridge = operations, feed_trigger, catalogue_bridge

    def close(self):
        if self.operations is not None:
            self.operations.close()
        if self.source_scans is not None:
            self.source_scans.close()
        if self.market is not None:
            self.market.close()


def compose_business_app(engine, *, catalog, style_catalog, market_factory, launch_runner, brand_runner,
                         feed_reader, push_config=None, source_history_factory=None, repricer_app_factory=None,
                         activity_review=False, business_operations_factory=None, feed_trigger_factory=None,
                         catalogue_bridge_factory=None, business_purchase_intake_factory=None,
                         rehearsal_workflows_factory=None, business_workflows_factory=None,
                         live_prices=None):
    """Build the business-mode app on ``engine`` with the reviewed factories.

    ``start_business_app`` supplies the production catalog, market, source
    runners and FEED reader, then adds Cognito sign-in and the listener. The
    local rehearsal (``mobile_app.rehearsal``) supplies safe local stand-ins
    through this same composition. Nothing here reads a secret or opens a
    listener; on failure the parts created so far are closed (not the engine).
    """
    from mobile_app.server import create_app
    from mobile_app.stock import InventoryBrowser
    from mobile_app.activity import ActivityBrowser
    from mobile_app.operations import OperationsBrowser
    from mobile_app.repricer_reports import BusinessRepricerReports
    from mobile_app.push_subscriptions import PushConfig, PushSubscriptionStore
    from mobile_app.source_jobs import SourceScanJobs
    from mobile_app.source_history import PostgresSourceHistory
    from mobile_app.market_search import StockxStyleMarketSearch

    source_scans = market = operations = None
    try:
        # Caller injection is the only activation path. The deployed bot calls
        # this factory without an argument, so business scan history stays off.
        if source_history_factory is not None and not callable(source_history_factory):
            raise ValueError("Supply a source history factory, not a storage setting.")
        history = source_history_factory(engine) if source_history_factory is not None else None
        if history is not None and (not isinstance(history, PostgresSourceHistory)
                                    or history.engine is not engine):
            raise ValueError("Business source history must use this shared PostgreSQL engine.")
        source_scans = SourceScanJobs(launch_runner=launch_runner, brand_runner=brand_runner,
                                      feed_reader=feed_reader, history=history)
        # Subscription writes are isolated from inventory and remain off unless
        # explicitly injected. No VAPID secret or delivery is configured here.
        push_config = push_config if push_config is not None else PushConfig()
        push_store = PushSubscriptionStore(engine) if push_config.enabled else None
        # App repricer controls exist only when the reviewed standalone handoff
        # injects them; the deployed bot calls this factory without one.
        repricer_app = None
        if repricer_app_factory is not None:
            from mobile_app.repricer_app_routes import AppRepricer
            repricer_app = repricer_app_factory(engine)
            if not isinstance(repricer_app, AppRepricer) or repricer_app.scope != "business":
                raise ValueError("Supply business-scoped app repricer controls.")
        if type(activity_review) is not bool:
            raise ValueError("Activity review must be an explicit boolean.")
        # Business sync/retry/reconcile/link writes exist only when the reviewed
        # standalone handoff injects them; the deployed bot passes no factory.
        if business_operations_factory is not None:
            from mobile_app.business_operations import BusinessOperations
            if not callable(business_operations_factory):
                raise ValueError("Supply a business operations factory, not a setting.")
            operations = business_operations_factory(engine)
            if (not isinstance(operations, BusinessOperations) or operations.scope != "business"
                    or operations.engine is not engine):
                raise ValueError("Business operations must use this shared PostgreSQL engine.")
        # The FEED scan button exists only when a reviewed factory returns a bridge
        # (both queues configured); None leaves its routes unregistered.
        feed_trigger = None
        if feed_trigger_factory is not None:
            from mobile_app.feed_trigger import FeedScanBridge
            if not callable(feed_trigger_factory):
                raise ValueError("Supply a FEED trigger factory, not a setting.")
            feed_trigger = feed_trigger_factory(engine)
            if feed_trigger is not None and (not isinstance(feed_trigger, FeedScanBridge)
                                            or feed_trigger.engine is not engine):
                raise ValueError("The FEED scan bridge must use this shared PostgreSQL engine.")
        # Catalogue style checks exist only when a reviewed factory returns a bridge
        # (both catalogue queues configured); None leaves the check unavailable.
        catalogue_bridge = None
        if catalogue_bridge_factory is not None:
            from mobile_app.catalogue_bridge import BusinessCatalogueBridge
            if not callable(catalogue_bridge_factory):
                raise ValueError("Supply a catalogue bridge factory, not a setting.")
            catalogue_bridge = catalogue_bridge_factory(engine)
            if catalogue_bridge is not None and (not isinstance(catalogue_bridge, BusinessCatalogueBridge)
                                                 or catalogue_bridge.engine is not engine):
                raise ValueError("The catalogue bridge must use this shared PostgreSQL engine.")
        # Live purchase intake exists only when the reviewed handoff approved
        # it and injected this factory; otherwise /api/intake/* stays 403.
        business_intake = None
        if business_purchase_intake_factory is not None:
            from mobile_app.business_purchase_intake import BusinessPurchaseIntake
            if not callable(business_purchase_intake_factory):
                raise ValueError("Supply a purchase intake factory, not a setting.")
            business_intake = business_purchase_intake_factory(engine)
            if (not isinstance(business_intake, BusinessPurchaseIntake) or business_intake.scope != "business"
                    or business_intake.engine is not engine):
                raise ValueError("Business purchase intake must use this shared PostgreSQL engine.")
        from mobile_app.activity_attention import ActivityReviewer
        reviewer = ActivityReviewer(engine) if activity_review else None
        browser = InventoryBrowser(engine)
        market = market_factory()
        workflows = {}
        if rehearsal_workflows_factory is not None and business_workflows_factory is not None:
            raise ValueError("Choose the local-copy or the business workflows, not both.")
        if business_workflows_factory is not None:
            # Production Edit/Delete/sales/packing: only the reviewed handoff
            # approving app workflows supplies this factory.
            from mobile_app.business_workflows import WORKFLOW_NAMES
            from mobile_app.workflow_storage import validate_workflow_storage
            validate_workflow_storage(engine, "business", None)
            if not callable(business_workflows_factory):
                raise ValueError("Supply a business workflow factory, not a setting.")
            workflows = business_workflows_factory(engine)
            if not isinstance(workflows, dict) or set(workflows) != WORKFLOW_NAMES or any(
                    getattr(controller, "engine", None) is not engine
                    or getattr(controller, "scope", None) != "business"
                    for controller in workflows.values()):
                raise ValueError("Business workflows must share this PostgreSQL engine.")
        elif rehearsal_workflows_factory is not None:
            # This is a local-copy testing hook, never supplied by the business
            # starter or a production handoff. Validate before registering any
            # route that can write a workflow record.
            from mobile_app.workflow_storage import validate_workflow_storage
            validate_workflow_storage(engine, "business_rehearsal", None)
            if not callable(rehearsal_workflows_factory):
                raise ValueError("Supply an explicit local rehearsal workflow factory.")
            workflows = rehearsal_workflows_factory(engine)
            expected = {"inventory_edits", "inventory_lifecycle", "receiving", "carton_packing",
                        "direct_sales", "shipments", "sync_resolution", "repricer_exception"}
            if not isinstance(workflows, dict) or set(workflows) != expected or any(
                    getattr(controller, "engine", None) is not engine or
                    getattr(controller, "scope", None) != "business_rehearsal"
                    for controller in workflows.values()):
                raise ValueError("Rehearsal workflows must share this local copy's engine.")
        app = create_app(inventory_browser=browser, activity_browser=ActivityBrowser(engine),
                         operations_browser=OperationsBrowser(engine),
                         repricer_reports=BusinessRepricerReports(engine),
                         push_config=push_config, push_store=push_store,
                         inventory_mode="business_readonly", repricer_app=repricer_app,
                         activity_reviewer=reviewer, business_operations=operations, feed_trigger=feed_trigger,
                         catalogue_bridge=catalogue_bridge, business_intake=business_intake,
                         business_rehearsal_workflows=bool(workflows) and business_workflows_factory is None,
                         business_workflows=bool(workflows) and business_workflows_factory is not None,
                         live_prices=live_prices,
                         **workflows,
                         source_scans=source_scans, catalog=catalog,
                         market=market, market_search=StockxStyleMarketSearch(
                             read_json=style_catalog.read_json, seller_market=market,
                             inventory_lookup=browser.get, live_prices=live_prices))
        return BusinessComposition(app, source_scans=source_scans, market=market, operations=operations,
                                   feed_trigger=feed_trigger, catalogue_bridge=catalogue_bridge)
    except Exception:
        if operations is not None:
            operations.close()
        if source_scans is not None:
            source_scans.close()
        if market is not None:
            market.close()
        raise


def start_business_app(*, push_config=None, source_history_factory=None, repricer_app_factory=None,
                       activity_review=False, business_operations_factory=None, feed_trigger_factory=None,
                       catalogue_bridge_factory=None, business_purchase_intake_factory=None,
                       business_workflows_factory=None):
    enabled = os.getenv("PHONE_APP_ENABLED", "0")
    if enabled == "0":
        return None
    if enabled != "1":
        raise ValueError("PHONE_APP_ENABLED must be 0 or 1.")
    # Business composition is limited to the explicitly selected standalone runtime.
    if os.getenv("INVENTORYIQ_RUNTIME") != "standalone" or os.getenv("CREDENTIALS_BACKEND") != "aws":
        raise ValueError("Business app requires the standalone runtime and AWS credentials.")
    from sqlalchemy import make_url
    from mobile_app.business_auth import protect_business
    from mobile_app.brand_scans import scan_brand_sources, scan_launch_bids
    from mobile_app.feed_sync import load_feed_scan_from_s3
    from mobile_app.catalog import StockxCatalog
    from mobile_app.market_search import StockxStyleCatalog, StockxStyleMarketSearch
    from mobile_app.market_queue import configured_market
    from mobile_app.live_prices import StockxLivePrices
    from services.database import create_engine_for_url
    from services.credentials import _read_secret
    from waitress import create_server

    url = os.getenv("DATABASE_URL", "")
    if make_url(url).get_backend_name() != "postgresql":
        raise ValueError("Business app requires the configured shared PostgreSQL database.")
    secret_id = os.getenv("PHONE_SESSION_SECRET_ARN", "").strip()
    if not secret_id:
        raise ValueError("Configure a separate business-login session secret.")
    allowed_emails = json.loads(os.getenv("PHONE_ALLOWED_EMAILS", "[]"))
    if not isinstance(allowed_emails, list) or not all(isinstance(value, str) for value in allowed_emails):
        raise ValueError("PHONE_ALLOWED_EMAILS must be a JSON list of email addresses.")
    secret = _read_secret(secret_id)
    if set(secret) != {"session_key"}:
        raise ValueError("Business session secret must contain only session_key.")
    engine = create_engine_for_url(url)
    style_catalog = StockxStyleCatalog(headers_fn=business_headers)
    live_prices = StockxLivePrices(headers=business_headers)
    launch_catalog = StockxStyleMarketSearch(read_json=style_catalog.read_json)
    bucket = os.getenv("DEPLOYMENT_BUCKET", "").strip()
    def read_feed():
        if os.getenv("PHONE_FEED_ENABLED", "0") != "1" or not bucket:
            return None
        import boto3
        return load_feed_scan_from_s3(
            boto3.client("s3", region_name=os.getenv("AWS_REGION") or "ca-central-1"), bucket=bucket)

    composition = None
    try:
        composition = compose_business_app(
            engine, catalog=StockxCatalog(headers_fn=business_headers),
            style_catalog=style_catalog, market_factory=configured_market,
            launch_runner=lambda: scan_launch_bids(launch_catalog, live_prices),
            brand_runner=lambda category: scan_brand_sources("brand_catalogue", category=category),
            feed_reader=read_feed, push_config=push_config, source_history_factory=source_history_factory,
            repricer_app_factory=repricer_app_factory, activity_review=activity_review,
            business_operations_factory=business_operations_factory, feed_trigger_factory=feed_trigger_factory,
            catalogue_bridge_factory=catalogue_bridge_factory,
            business_purchase_intake_factory=business_purchase_intake_factory,
            business_workflows_factory=business_workflows_factory,
            # Read-only market-data GETs with the AWS-held StockX token.
            live_prices=live_prices)
        protect_business(composition.app, origin=os.getenv("PHONE_PUBLIC_ORIGIN", ""),
            issuer=os.getenv("PHONE_COGNITO_ISSUER", ""), client_id=os.getenv("PHONE_COGNITO_CLIENT_ID", ""),
            allowed_emails=allowed_emails, session_key=secret["session_key"])
        server = create_server(composition.app, host="0.0.0.0", port=8080, threads=4,
                               max_request_body_size=4 * 1024 * 1024, expose_tracebacks=False,
                               clear_untrusted_proxy_headers=True)
        return BusinessServer(server, engine, composition.source_scans, composition.market,
                              composition.operations, composition.feed_trigger, composition.catalogue_bridge)
    except Exception:
        if composition is not None:
            composition.close()
        engine.dispose()
        raise
