"""Phone barcode/printing prototype with optional read-only StockX catalog access."""

from __future__ import annotations

import argparse
from dataclasses import asdict
from hashlib import sha256
import hmac
import re
import secrets
import time
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import cv2
import numpy as np
import zxingcpp
from flask import Flask, jsonify, request, render_template, send_file, send_from_directory, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix
from itsdangerous import URLSafeTimedSerializer, BadData

from services.barcode_decoder import decode_barcodes
from mobile_app.catalog import CatalogError, StockxCatalog, valid_gtin
from mobile_app.print_pdf import build_print_test_pdf
from mobile_app.purchase_sources import ranked_purchase_sources
from services.stockx_market_history import MarketHistoryError
from services.label_preprocessing import (
    ImageValidationError,
    ImageVariant,
    decode_oriented_image,
    validate_image_bytes,
)


STATIC_DIR = Path(__file__).parent / "static"
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
TEST_GTIN = "0012345678905"
ASSETS = {
    "stockx-order-review.mjs",
    "feed.svg", "market.svg",
    "settings.mjs", "batch-intake.mjs", "batch-review.mjs", "batch-motion.css", "inventory-response.mjs",
    "product-picker.mjs", "sync-resolution.mjs", "repricer-exception.mjs",
    "inventory-lifecycle.mjs",
    "inventory-edit.mjs", "guided-form.mjs",
    "app.js", "print.js", "inventory.mjs", "intake-mode.mjs", "receipt.mjs", "stock.mjs", "inventory-detail.mjs", "activity.mjs", "attention.mjs", "operations.mjs", "sheet-retry.mjs", "listing-links.mjs", "business-operations.mjs", "manual-order-sync.mjs", "cartons.mjs", "direct-sales.mjs", "receiving.mjs", "shipments.mjs", "repricer.mjs", "repricer-controls.mjs", "reconcile.mjs", "reconcile-apply.mjs", "push-consent.mjs", "purchase-tax.mjs", "scan-state.mjs", "decode-response.mjs", "product-lookup.mjs", "seller-market.mjs", "research.mjs", "feed-trigger.mjs", "feed-market.mjs", "styles.css", "manifest.webmanifest", "icon.svg",
}


def asset_version() -> str:
    # A single version keeps relative module imports on the same asset release.
    digest = sha256()
    for name in sorted(ASSETS):
        digest.update(name.encode() + b"\0")
        digest.update(sha256((STATIC_DIR / name).read_bytes()).digest())
    return digest.hexdigest()[:24]


def render_barcode(value: str) -> np.ndarray:
    if hasattr(zxingcpp, "create_barcode"):
        barcode = zxingcpp.create_barcode(value, zxingcpp.BarcodeFormat.EAN13)
        return np.asarray(zxingcpp.write_barcode_to_image(barcode, scale=4))
    return np.asarray(zxingcpp.write_barcode(
        zxingcpp.BarcodeFormat.EAN13, value, width=570, height=180,
    ))


def create_app(*, trust_preview_proxy: bool = False, catalog=None, inventory=None, purchase_sources=None,
               inventory_browser=None, inventory_mode="local_test", market=None, market_search=None,
               source_scans=None, activity_browser=None, operations_browser=None,
               repricer_preview=None, repricer_reports=None, reconcile_preview=None,
               reconcile_apply=None,
               push_config=None, push_store=None, local_push=None, catalogue_bridge=None,
               manual_jobs=None, sheet_retry=None, listing_links=None, carton_packing=None, direct_sales=None,
               receiving=None, shipments=None, inventory_edits=None, inventory_lifecycle=None,
               receipt_extractor=None, repricer_app=None, activity_reviewer=None,
               feed_trigger=None, business_operations=None, business_intake=None,
               business_rehearsal_workflows=False, sync_resolution=None, repricer_exception=None,
               business_workflows=False, live_prices=None) -> Flask:
    from mobile_app.push_subscriptions import PushConfig
    from mobile_app.push_routes import register_push_routes
    from mobile_app.repricer_controls import register_repricer_controls
    from mobile_app.repricer_app_routes import register_repricer_app
    from mobile_app.reconcile_preview import register_reconcile_preview
    from mobile_app.inventory_detail import register_inventory_detail
    from mobile_app.manual_jobs import register_manual_jobs
    from mobile_app.isolated_sheet_retry import register_sheet_retry
    from mobile_app.carton_routes import register_cartons
    from mobile_app.direct_sale_routes import register_direct_sales
    from mobile_app.receiving_routes import register_receiving
    from mobile_app.shipment_routes import register_shipments
    from mobile_app.listing_link_routes import register_listing_links
    from mobile_app.isolated_reconcile_apply import register_reconcile_apply
    from mobile_app.local_push import LocalPreviewPush
    from mobile_app.inventory_edit_routes import register_inventory_edits
    from mobile_app.activity_routes import register_activity_routes
    from mobile_app.inventory_lifecycle_routes import register_inventory_lifecycle

    push_config = push_config if push_config is not None else PushConfig()
    if not isinstance(push_config, PushConfig) or (push_config.enabled and push_store is None):
        raise ValueError("Enabled push requires explicit configuration and a subscription store.")
    if local_push is not None and (
            not isinstance(local_push, LocalPreviewPush) or inventory_mode != "local_test"
            or not trust_preview_proxy or push_config is not local_push.config
            or push_store is not local_push.subscriptions):
        raise ValueError("Local push requires the protected isolated preview and its own store.")
    if inventory_mode not in {"local_test", "business_readonly"}:
        raise ValueError("Unknown inventory mode.")
    if inventory_mode == "business_readonly" and inventory is not None:
        raise ValueError("Business inventory is read-only; do not supply an intake writer.")
    intake_mode = "local_test"
    if business_intake is not None:
        from mobile_app.business_purchase_intake import BusinessPurchaseIntake
        if (inventory_mode != "business_readonly" or not isinstance(business_intake, BusinessPurchaseIntake)
                or business_intake.scope != "business"):
            raise ValueError("Business purchase intake requires business sign-in mode and its own controller.")
        # Same intake routes and UI as the isolated test; only the reviewed
        # standalone handoff supplies this controller.
        inventory, intake_mode = business_intake, "business"
    if inventory_mode == "business_readonly" and repricer_preview is not None:
        raise ValueError("Business repricer previews are disabled until separately reviewed.")
    if repricer_reports is not None and inventory_mode != "business_readonly":
        raise ValueError("Business repricer reports require read-only inventory mode.")
    if catalogue_bridge is not None and inventory_mode != "business_readonly":
        raise ValueError("Catalogue requests require business sign-in mode.")
    if feed_trigger is not None and inventory_mode != "business_readonly":
        raise ValueError("FEED scan requests require business sign-in mode.")
    if manual_jobs is not None and inventory_mode != "local_test":
        raise ValueError("Manual fake jobs require isolated test inventory mode.")
    if sheet_retry is not None and inventory_mode != "local_test":
        raise ValueError("Test Sheet retry requires isolated test inventory mode.")
    if type(business_rehearsal_workflows) is not bool:
        raise ValueError("Rehearsal workflow opt-in must be a boolean.")
    if business_rehearsal_workflows and inventory_mode != "business_readonly":
        raise ValueError("Rehearsal workflows require business sign-in mode.")
    if type(business_workflows) is not bool:
        raise ValueError("Business workflow opt-in must be a boolean.")
    if business_workflows and (inventory_mode != "business_readonly" or business_rehearsal_workflows):
        raise ValueError("Business workflows require business sign-in mode and no rehearsal bundle.")
    shared_workflows = business_rehearsal_workflows or business_workflows
    batch_intake_enabled = inventory is not None
    workflow_controllers = (carton_packing, direct_sales, receiving, shipments, inventory_edits, inventory_lifecycle)
    if inventory_mode != "local_test" and not shared_workflows and any(workflow_controllers):
        raise ValueError("Test workflows require isolated test inventory mode or explicit rehearsal opt-in.")
    workflow_scope = ("business" if business_workflows else
                      "business_rehearsal" if business_rehearsal_workflows else "isolated_test")
    if any(
            getattr(controller, "scope", None) != workflow_scope
            for controller in workflow_controllers if controller is not None):
        raise ValueError("Workflows require controllers guarded for this app's scope.")
    if any(controller is not None for controller in (sync_resolution, repricer_exception)) and not business_rehearsal_workflows:
        raise ValueError("Issue repair requires the explicitly guarded rehearsal workflow bundle.")
    if receipt_extractor is not None and (inventory_mode != "local_test" or not trust_preview_proxy):
        raise ValueError("Receipt photos require the protected isolated HTTPS preview.")
    if business_operations is not None and (
            inventory_mode != "business_readonly"
            or any(value is not None for value in (manual_jobs, sheet_retry, listing_links, reconcile_apply))):
        raise ValueError("Business operations require business sign-in mode and no isolated controls.")
    from jinja2 import ChoiceLoader, FileSystemLoader
    app = Flask(__name__, static_folder=None)
    app.jinja_loader = ChoiceLoader([app.jinja_loader, FileSystemLoader(str(STATIC_DIR))])
    current_asset_version = asset_version()

    @app.template_global()
    def asset_url(name):
        return url_for("asset", name=name, version=current_asset_version)

    @app.context_processor
    def navigation_options():
        inventory_links = [("/stock", "Overview")]
        if intake_mode == "business" or (inventory_mode == "local_test"
                                          and not app.extensions.get("business_auth_origin")):
            inventory_links.append(("/inventory", "Add purchase"))
        inventory_links.extend((path, label) for path, label, controller in (
            ("/receiving", "Pending arrivals", receiving),
            ("/direct-sales", "Record a sale", direct_sales),
            ("/cartons", "Cartons", carton_packing),
            ("/shipments", "Shipments", shipments),
        ) if controller is not None)
        operations_links = [("/operations", "Overview"), ("/repricer", "Repricer")]
        if reconcile_preview is not None or reconcile_apply is not None:
            operations_links.append(("/reconcile", "Sheet differences"))
        return {"inventory_links": inventory_links, "operations_links": operations_links,
                "unit_edit_enabled": inventory_edits is not None,
                "unit_delete_enabled": inventory_lifecycle is not None}

    workflow_token_keys = tuple(key for feature, key in (
        (business_operations, "business_operations_csrf"), (sync_resolution, "sync_resolution_csrf"),
        (repricer_exception, "repricer_exception_csrf"), (repricer_app, "repricer_app_csrf"),
        (repricer_preview, "repricer_preview_csrf"), (activity_reviewer, "activity_review_csrf"),
        (inventory_edits, "inventory_edit_csrf"), (inventory_lifecycle, "inventory_lifecycle_csrf"),
        (receiving, "receiving_csrf"), (carton_packing, "cartons_csrf"), (direct_sales, "direct_sales_csrf"),
        (shipments, "shipments_csrf"), (sheet_retry, "sheet_retry_csrf"), (listing_links, "listing_links_csrf"),
        (manual_jobs, "manual_jobs_csrf"), (reconcile_apply, "reconcile_apply_csrf"),
        (business_intake, "business_intake_csrf"),
    ) if feature is not None)

    @app.before_request
    def initialize_page_workflow_tokens():
        # Config requests run concurrently in the browser. Initialize all tokens
        # in the preceding HTML response so separate signed-cookie updates cannot
        # overwrite another workflow's freshly created token.
        if (request.method != "GET" or request.path.startswith(("/api/", "/assets/"))
                or not (session.get("authenticated_at") or session.get("business_user"))):
            return None
        if request.path not in {"/", "/stock", "/inventory", "/research", "/operations", "/activity",
                                "/batch", "/receiving", "/cartons", "/direct-sales", "/shipments", "/repricer", "/reconcile"} and not request.path.startswith(("/stock/", "/stockx-order/")):
            return None
        for key in workflow_token_keys:
            if key not in session:
                session[key] = secrets.token_urlsafe(32)
    from mobile_app.sync_resolution_routes import register_sync_resolution
    from mobile_app.repricer_exception_routes import register_repricer_exception
    register_sync_resolution(app, controller=sync_resolution)
    register_repricer_exception(app, controller=repricer_exception)
    app.extensions["business_purchase_intake"] = intake_mode == "business"
    register_repricer_controls(app, preview=repricer_preview, business_reports=repricer_reports)
    register_repricer_app(app, controller=repricer_app, inventory_mode=inventory_mode)
    if business_operations is not None:
        # Same route shapes as the isolated controls; registered only when injected.
        from mobile_app.business_operations import register_business_operations
        register_business_operations(app, controller=business_operations)
    else:
        register_manual_jobs(app, controller=manual_jobs)
        register_sheet_retry(app, controller=sheet_retry)
        register_listing_links(app, controller=listing_links, inventory_mode=inventory_mode)
    register_cartons(app, controller=carton_packing, scope=workflow_scope)
    register_direct_sales(app, controller=direct_sales, scope=workflow_scope)
    register_receiving(app, controller=receiving, scope=workflow_scope)
    register_shipments(app, controller=shipments, scope=workflow_scope)
    register_inventory_edits(app, controller=inventory_edits, scope=workflow_scope)
    activity_features = {name for name, enabled in (
        ("receiving", receiving is not None), ("repricer_checks", repricer_app is not None),
        ("repricer_reports", repricer_reports is not None or repricer_preview is not None),
        ("comparison", sync_resolution is not None), ("sheet_retry", business_operations is not None),
        ("manual_sync", business_operations is not None), ("stockx_order_review", business_operations is not None),
        ("feed_scan", feed_trigger is not None),
        ("catalogue", catalogue_bridge is not None),
    ) if enabled}
    register_activity_routes(app, browser=activity_browser, reviewer=activity_reviewer,
                             inventory_browser=inventory_browser, action_features=activity_features,
                             direct_sales_enabled=direct_sales is not None, workflow_scope=workflow_scope)
    register_push_routes(app, push_config=push_config, push_store=push_store, local_push=local_push)
    register_inventory_lifecycle(app, controller=inventory_lifecycle, scope=workflow_scope)
    register_reconcile_preview(app, preview=reconcile_preview, inventory_mode=inventory_mode)
    if business_operations is None:
        register_reconcile_apply(app, controller=reconcile_apply, inventory_mode=inventory_mode)
    register_inventory_detail(app, browser=inventory_browser, inventory_mode=inventory_mode)
    catalog = catalog if catalog is not None else StockxCatalog()
    app.config["MAX_CONTENT_LENGTH"] = MAX_IMAGE_BYTES
    review_signer = URLSafeTimedSerializer(secrets.token_bytes(32), salt="phone-intake-review")
    if trust_preview_proxy:
        # The preview launcher binds loopback and runs exactly one cloudflared
        # proxy. Trust its scheme only; never trust forwarded host/client IPs.
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=0, x_proto=1, x_host=0,
                                  x_port=0, x_prefix=0)

        @app.before_request
        def require_local_proxy():
            if request.remote_addr not in {"127.0.0.1", "::1"}:
                return jsonify(error="Preview proxy accepts loopback connections only."), 403

    @app.after_request
    def protect_response(response):
        if (request.endpoint == "asset" and request.view_args.get("version") == current_asset_version
                and response.status_code in {200, 206, 304}
                and not app.session_interface.should_set_cookie(app, session)):
            response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(self), microphone=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' blob: data: https://images.stockx.com; media-src 'self' blob:; "
            "connect-src 'self'; object-src 'none'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'self'"
        )
        return response

    @app.get("/")
    def index():
        return render_template("index.html", current_section="scan", batch_intake_enabled=batch_intake_enabled)

    @app.get("/batch")
    def batch_review_page():
        if not batch_intake_enabled:
            return "Batch intake is unavailable.", 404
        style_purchase = request.args.get("style_purchase") == "1"
        return render_template("batch-review.html", current_section="inventory" if style_purchase else "scan",
                               style_purchase=style_purchase)

    @app.get("/inventory")
    def inventory_page():
        return render_template("inventory.html", current_section="inventory", batch_intake_enabled=batch_intake_enabled)

    @app.get("/stock")
    def stock_page():
        return render_template("stock.html", current_section="inventory")

    @app.get("/activity")
    def activity_page():
        return render_template("activity.html", current_section="activity")

    @app.get("/settings")
    def settings_page():
        can_sign_out = any(name in app.view_functions for name in ("business_logout", "rehearsal_logout"))
        return render_template("settings.html", current_section="settings", can_sign_out=can_sign_out)

    @app.get("/operations")
    def operations_page():
        return render_template("operations.html", current_section="operations")

    @app.get("/cartons")
    def cartons_page():
        if inventory_mode != "local_test" and not shared_workflows:
            return jsonify(error="Not found."), 404
        return render_template("cartons.html", current_section="inventory")

    @app.get("/direct-sales")
    def direct_sales_page():
        if inventory_mode != "local_test" and not shared_workflows:
            return jsonify(error="Not found."), 404
        return render_template("direct-sales.html", current_section="inventory")

    @app.get("/receiving")
    def receiving_page():
        if inventory_mode != "local_test" and not shared_workflows:
            return jsonify(error="Not found."), 404
        return render_template("receiving.html", current_section="inventory")

    @app.get("/shipments")
    def shipments_page():
        if inventory_mode != "local_test" and not shared_workflows:
            return jsonify(error="Not found."), 404
        return render_template("shipments.html", current_section="inventory")

    @app.get("/repricer")
    def repricer_page():
        return render_template("repricer.html", current_section="operations")

    @app.get("/service-worker.js")
    def service_worker():
        response = send_from_directory(STATIC_DIR, "service-worker.js", mimetype="text/javascript")
        response.headers["Service-Worker-Allowed"] = "/"
        return response

    @app.get("/research")
    def research_page():
        return render_template("research.html", current_section="research")

    @app.get("/api/stock")
    def stock_list():
        if inventory_browser is None:
            return jsonify(error="No inventory connection is configured on this server."), 503
        if set(request.args) - {"query", "status", "after", "limit", "view"} or any(len(request.args.getlist(key)) != 1 for key in request.args):
            return jsonify(error="Invalid inventory search parameters."), 400
        try:
            view = {"view": request.args["view"]} if "view" in request.args else {}
            result = inventory_browser.browse(query=request.args.get("query", ""),
                status=request.args.get("status", ""), after=request.args.get("after", ""),
                limit=int(request.args.get("limit", "50")), **view)
            # rehearsal_workflows shows the unit/inventory workflow buttons;
            # copy_data says they act on the local copy (pages show a note).
            extra = {"rehearsal_workflows": True} if shared_workflows else {}
            if business_rehearsal_workflows:
                extra["copy_data"] = True
            if intake_mode == "business":
                extra["intake_enabled"] = True
            return jsonify(**result, mode=inventory_mode, read_only=True, **extra)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception as exc:
            app.logger.warning("Inventory browse failed (%s)", type(exc).__name__)
            return jsonify(error="Could not read inventory. No records were changed; retry the search."), 503

    @app.get("/api/operations")
    def operations_snapshot():
        if operations_browser is None:
            return jsonify(error="Operations status is not configured on this server."), 503
        if request.args:
            return jsonify(error="Operations status takes no search parameters."), 400
        try:
            return jsonify(**operations_browser.snapshot())
        except Exception as exc:
            app.logger.warning("Operations status failed (%s)", type(exc).__name__)
            return jsonify(error="Could not read operations status. Retry shortly."), 503

    @app.post("/api/market-search")
    def search_market():
        market_deadline = time.monotonic() + 26
        rejected = check_scan_request()
        if rejected is not None:
            return rejected
        if request.content_length is None or request.content_length > 1024:
            return jsonify(error="Send one style code or inventory ID at a time."), 400
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) not in ({"identifier", "size"}, {"identifier", "size", "view"}):
            return jsonify(error="Enter a style code or inventory ID and optional size."), 400
        if "view" in body and (body["view"] not in ("product", "catalog") or body["size"] is not None):
            return jsonify(error="Catalog lookup takes a style code without a size."), 400
        if market_search is None:
            return jsonify(error="Seller market search is not configured on this server."), 503
        try:
            if "view" in body:
                return jsonify(market_search.search(body["identifier"], deadline=market_deadline, catalog_view=body["view"]))
            return jsonify(market_search.search(body["identifier"], body["size"], deadline=market_deadline))
        except CatalogError as exc:
            return jsonify(error=str(exc)), exc.status
        except MarketHistoryError as exc:
            # 503, not 502: Cloudflare replaces 502 bodies with its own HTML page,
            # which would hide this specific reason from the phone.
            return jsonify(error=str(exc)), 503
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception as exc:
            app.logger.warning("Market search failed (%s)", type(exc).__name__)
            return jsonify(error="Seller market search could not finish. Retry shortly."), 503

    @app.get("/api/source-scans/the_feed")
    def feed_results():
        if source_scans is None:
            return jsonify(error="Source scans are not configured on this server."), 503
        return jsonify(source_scans.feed())

    @app.post("/api/catalogue/check")
    def start_catalogue_check():
        from mobile_app.catalogue_bridge import CatalogueBridgeError

        if (not session.get("business_user") or session.get("business_until", 0) <= time.time()):
            return jsonify(error="Sign in to the business app to request a catalogue check."), 401
        origin = app.extensions.get("business_auth_origin")
        if not origin:
            return jsonify(error="Catalogue checks require business sign-in configuration."), 503
        if (not request.is_secure or request.headers.get("Origin") != origin
                or request.headers.get("X-Scan-Request") != "1"
                or request.headers.get("Sec-Fetch-Site") == "cross-site"):
            return jsonify(error="Open the signed-in app to request a catalogue check."), 403
        if catalogue_bridge is None:
            return jsonify(error="Catalogue checks are not configured on this server."), 503
        if request.content_length is None or request.content_length > 256 or not request.is_json:
            return jsonify(error="Send one catalogue style check."), 400
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"request_id", "style_code", "discount_percent"}:
            return jsonify(error="Send one catalogue style check."), 400
        try:
            result = catalogue_bridge.submit(owner=session["business_user"], **body)
            return jsonify(result), 202
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except CatalogueBridgeError as exc:
            return jsonify(error=str(exc)), 503
        except Exception as exc:
            app.logger.warning("Catalogue check request failed (%s)", type(exc).__name__)
            return jsonify(error="Catalogue check could not be started. Retry later."), 503

    @app.get("/api/catalogue/check/capability")
    def catalogue_check_capability():
        if not session.get("business_user") or session.get("business_until", 0) <= time.time():
            return jsonify(error="Sign in to the business app."), 401
        return jsonify(available=bool(catalogue_bridge is not None and app.extensions.get("business_auth_origin")))

    @app.post("/api/catalogue/bulk")
    def start_catalogue_bulk():
        from mobile_app.catalogue_bulk_coordinator import submit
        if not session.get("business_user") or session.get("business_until", 0) <= time.time():
            return jsonify(error="Sign in to the business app."), 401
        origin = app.extensions.get("business_auth_origin")
        if (not origin or not request.is_secure or request.headers.get("Origin") != origin
                or request.headers.get("X-Scan-Request") != "1"
                or request.headers.get("Sec-Fetch-Site") == "cross-site"):
            return jsonify(error="Open the signed-in app to request a catalogue check."), 403
        if catalogue_bridge is None or source_scans is None:
            return jsonify(error="Catalogue checks are unavailable."), 503
        if request.content_length is None or request.content_length > 512 or not request.is_json:
            return jsonify(error="Invalid catalogue check."), 400
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"request_id", "snapshot_id", "discount_percent"}:
            return jsonify(error="Invalid catalogue check."), 400
        current = source_scans.feed()
        if not body["snapshot_id"] or current.get("snapshot_id") != body["snapshot_id"]:
            return jsonify(error="FEED snapshot changed. Reload it first."), 409
        try:
            return jsonify(submit(catalogue_bridge, owner=session["business_user"], **body)), 202
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception as exc:
            app.logger.warning("Bulk catalogue request failed (%s)", type(exc).__name__)
            return jsonify(error="Could not queue check. Review Activity before retrying."), 503

    @app.get("/api/catalogue/bulk/<request_id>")
    def catalogue_bulk_status(request_id):
        from mobile_app.catalogue_bulk_coordinator import status
        if not session.get("business_user") or session.get("business_until", 0) <= time.time():
            return jsonify(error="Sign in to the business app."), 401
        if catalogue_bridge is None or not app.extensions.get("business_auth_origin"):
            return jsonify(error="Catalogue checks are unavailable."), 503
        try:
            after = int(request.args.get("after", "-1"))
            result = status(catalogue_bridge, owner=session["business_user"], request_id=request_id, after=after)
            return jsonify(result) if result is not None else (jsonify(error="Check not found."), 404)
        except (ValueError, TypeError):
            return jsonify(error="Check not found."), 404

    @app.get("/api/catalogue/check/<request_id>")
    def catalogue_check_status(request_id):
        if not session.get("business_user") or session.get("business_until", 0) <= time.time():
            return jsonify(error="Sign in to the business app."), 401
        if catalogue_bridge is None or not app.extensions.get("business_auth_origin"):
            return jsonify(error="Catalogue checks are not configured on this server."), 503
        try:
            result = catalogue_bridge.status(owner=session["business_user"], request_id=request_id)
        except ValueError:
            return jsonify(error="Catalogue check not found."), 404
        except Exception as exc:
            app.logger.warning("Catalogue check status failed (%s)", type(exc).__name__)
            return jsonify(error="Could not read catalogue check Activity."), 503
        return jsonify(result) if result is not None else (jsonify(error="Catalogue check not found."), 404)

    if feed_trigger is not None:
        # Registered only when a bridge is injected explicitly; default off.
        @app.post("/api/feed/scan")
        def start_feed_scan():
            from mobile_app.feed_trigger import FeedScanBusy, FeedTriggerError

            if (not session.get("business_user") or session.get("business_until", 0) <= time.time()):
                return jsonify(error="Sign in to the business app to run a FEED scan."), 401
            origin = app.extensions.get("business_auth_origin")
            if not origin:
                return jsonify(error="FEED scans require business sign-in configuration."), 503
            if (not request.is_secure or request.headers.get("Origin") != origin
                    or request.headers.get("X-Scan-Request") != "1"
                    or request.headers.get("Sec-Fetch-Site") == "cross-site"):
                return jsonify(error="Open the signed-in app to run a FEED scan."), 403
            if request.content_length is None or request.content_length > 128 or not request.is_json:
                return jsonify(error="Send one FEED scan request."), 400
            body = request.get_json(silent=True)
            if not isinstance(body, dict) or set(body) != {"request_id"}:
                return jsonify(error="Send one FEED scan request."), 400
            try:
                return jsonify(feed_trigger.start(owner=session["business_user"], **body)), 202
            except FeedScanBusy as exc:
                return jsonify(error=str(exc), scan=exc.scan), 409
            except ValueError as exc:
                return jsonify(error=str(exc)), 400
            except FeedTriggerError as exc:
                return jsonify(error=str(exc)), 503
            except Exception as exc:
                app.logger.warning("FEED scan request failed (%s)", type(exc).__name__)
                return jsonify(error="The FEED scan could not be started. Retry later."), 503

        @app.get("/api/feed/scan")
        def feed_scan_status():
            if not session.get("business_user") or session.get("business_until", 0) <= time.time():
                return jsonify(error="Sign in to the business app."), 401
            if not app.extensions.get("business_auth_origin"):
                return jsonify(error="FEED scans require business sign-in configuration."), 503
            try:
                return jsonify(feed_trigger.status(owner=session["business_user"]))
            except Exception as exc:
                app.logger.warning("FEED scan status failed (%s)", type(exc).__name__)
                return jsonify(error="Could not read FEED scan Activity."), 503

    @app.post("/api/source-scans/launch/<job_id>/ranking")
    def rank_launch_scan(job_id):
        rejected = check_scan_request()
        if rejected is not None:
            return rejected
        if source_scans is None:
            return jsonify(error="Source scans are not configured on this server."), 503
        if request.content_length is None or request.content_length > 256 or not request.is_json:
            return jsonify(error="Supply one CAD budget for an existing LAUNCH result."), 400
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"budget_cad"}:
            return jsonify(error="Supply one CAD budget for an existing LAUNCH result."), 400
        try:
            ranked = source_scans.rank_launch(job_id, body["budget_cad"])
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception as exc:
            app.logger.warning("Saved LAUNCH ranking failed (%s)", type(exc).__name__)
            return jsonify(error="Could not read this saved LAUNCH result. Retry shortly."), 503
        if ranked is None:
            return jsonify(error="This LAUNCH result is unavailable. Run a fresh scan."), 404
        return jsonify(ranked)

    @app.post("/api/source-scans/<source>")
    def start_source_scan(source):
        rejected = check_scan_request()
        if rejected is not None:
            return rejected
        if source_scans is None:
            return jsonify(error="Source scans are not configured on this server."), 503
        if request.content_length is None or request.content_length > 256:
            return jsonify(error="Choose one source scan."), 400
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"category"}:
            return jsonify(error="Choose one source scan."), 400
        try:
            return jsonify(source_scans.start(source, body["category"])), 202
        except ValueError as exc:
            return jsonify(error=str(exc)), 400

    @app.get("/api/source-scans/<source>")
    def source_scan_history(source):
        if source_scans is None:
            return jsonify(error="Source scans are not configured on this server."), 503
        if source not in {"launch", "brand_catalogue"}:
            return jsonify(error="Choose LAUNCH or Web Store history."), 404
        if set(request.args) - {"after", "limit"} or any(len(request.args.getlist(key)) != 1 for key in request.args):
            return jsonify(error="Invalid source history parameters."), 400
        try:
            return jsonify(source_scans.browse(source, after=request.args.get("after", ""),
                                               limit=int(request.args.get("limit", "20"))))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception as exc:
            app.logger.warning("Source history read failed (%s)", type(exc).__name__)
            return jsonify(error="Could not read saved source scans. Retry shortly."), 503

    @app.get("/api/source-scans/<source>/<job_id>")
    def source_scan_result(source, job_id):
        if (source_scans is None or source not in {"launch", "brand_catalogue"}
                or job_id != "latest" and not re.fullmatch(r"[0-9a-f]{32}", job_id)):
            return jsonify(error="Scan result not found."), 404
        try:
            result = source_scans.latest(source) if job_id == "latest" else source_scans.get(source, job_id)
        except Exception as exc:
            app.logger.warning("Source result read failed (%s)", type(exc).__name__)
            return jsonify(error="Could not read this saved scan. Retry shortly."), 503
        if result:
            return jsonify(result)
        message = "No completed scan yet. Run a scan first." if job_id == "latest" else "Scan result not found."
        return jsonify(error=message), 404

    @app.get("/assets/<path:name>")
    @app.get("/assets/<version>/<name>")
    def asset(name, version=None):
        if name not in ASSETS or (version is not None and version != current_asset_version):
            return jsonify(error="Asset not found."), 404
        response = send_from_directory(STATIC_DIR, name)
        if name.endswith(".mjs"):
            response.mimetype = "text/javascript"
        return response

    @app.get("/print-test")
    def print_test():
        return render_template("print-test.html")

    @app.get("/print-test.pdf")
    def print_test_pdf():
        return send_file(BytesIO(build_print_test_pdf()), mimetype="application/pdf",
                         as_attachment=True, download_name="inventoryiq-4x6-print-test.pdf")

    @app.get("/apple-touch-icon.png")
    def apple_icon():
        icon = np.full((180, 180, 3), (50, 61, 21), np.uint8)
        cv2.putText(icon, "IQ", (29, 119), cv2.FONT_HERSHEY_SIMPLEX, 2.5,
                    (140, 247, 213), 8, cv2.LINE_AA)
        return app.response_class(cv2.imencode(".png", icon)[1].tobytes(), mimetype="image/png")

    @app.get("/sample-barcode.png")
    def sample_barcode():
        # Synthetic calibration data only; never a carrier or StockX label.
        success, encoded = cv2.imencode(".png", render_barcode(TEST_GTIN))
        if not success:
            return jsonify(error="Could not render the test barcode."), 500
        return app.response_class(encoded.tobytes(), mimetype="image/png")

    def check_scan_request():
        # A custom header plus same-origin checks prevents foreign pages from
        # driving this local decoder. No CORS or business credentials are used.
        origin = request.headers.get("Origin")
        try:
            parsed_origin = urlsplit(origin) if origin else None
        except ValueError:
            return jsonify(error="Invalid request origin."), 403
        if (
            request.headers.get("X-Scan-Request") != "1"
            or request.headers.get("Sec-Fetch-Site") == "cross-site"
            or (parsed_origin and (
                parsed_origin.netloc != request.host
                or parsed_origin.scheme != request.scheme
            ))
        ):
            return jsonify(error="Open the scanner on this server before uploading."), 403

    def receipt_access():
        if not trust_preview_proxy or inventory_mode != "local_test" or inventory is None:
            return jsonify(error="Receipt photos are available only in the isolated phone preview."), 503
        if not request.is_secure:
            return jsonify(error="Open the HTTPS phone preview."), 403
        authenticated_at = session.get("authenticated_at")
        if not isinstance(authenticated_at, (int, float)) or not 0 <= time.time() - authenticated_at < 12 * 60 * 60:
            return jsonify(error="Sign in to the phone preview again."), 401
        return check_scan_request()

    @app.get("/api/receipt/config")
    def receipt_config():
        rejected = receipt_access()
        if rejected is not None:
            return rejected
        return jsonify(available=receipt_extractor is not None, max_bytes=MAX_IMAGE_BYTES)

    @app.post("/api/receipt/propose")
    def receipt_propose():
        rejected = receipt_access()
        if rejected is not None:
            return rejected
        if receipt_extractor is None:
            return jsonify(error="Receipt photo extraction is not enabled on this preview."), 503
        if request.content_length is None or not 0 < request.content_length <= MAX_IMAGE_BYTES:
            return jsonify(error="Choose one receipt photo up to 4 MB."), 413
        mime = request.mimetype
        if mime not in {"image/jpeg", "image/png", "image/webp"}:
            return jsonify(error="Choose a JPEG, PNG, or WebP receipt photo."), 415
        image = request.get_data(cache=False)
        try:
            detected = validate_image_bytes(image, content_type=mime, max_bytes=MAX_IMAGE_BYTES)
            if detected != mime:
                raise ImageValidationError("The photo type does not match its contents.")
            decoded = decode_oriented_image(image)
            if decoded.shape[0] * decoded.shape[1] > MAX_IMAGE_PIXELS:
                raise ImageValidationError("The receipt photo has too many pixels.")
        except ImageValidationError:
            return jsonify(error="Choose a valid receipt photo up to 4 MB."), 400
        from mobile_app.receipt_extraction import ReceiptExtractionError
        try:
            proposal = receipt_extractor.extract(image, mime_type=mime)
        except ReceiptExtractionError as exc:
            return jsonify(error=str(exc)), 422
        except Exception:
            # No raw receipt or provider content enters logs or errors.
            return jsonify(error="Receipt extraction is unavailable. Enter the receipt manually."), 503
        payload = asdict(proposal)
        payload["purchase_date"] = proposal.purchase_date.isoformat() if proposal.purchase_date else None
        for name in ("subtotal", "tax", "shipping", "discount", "total"):
            payload[name] = str(getattr(proposal, name)) if getattr(proposal, name) is not None else None
        for line in payload["lines"]:
            if line["printed_line_total"] is not None:
                line["printed_line_total"] = str(line["printed_line_total"])
        return jsonify(proposal=payload)

    def business_intake_csrf():
        if "business_intake_csrf" not in session:
            session["business_intake_csrf"] = secrets.token_urlsafe(32)
        return session["business_intake_csrf"]

    def check_business_intake(*, writing):
        # Business writes need the signed-in configured origin and a
        # session-bound token, as for business operations.
        if intake_mode != "business":
            return None
        origin = app.extensions.get("business_auth_origin")
        if not origin or not session.get("business_user") or session.get("business_until", 0) <= time.time():
            return jsonify(error="Sign in to the business app before adding inventory."), 401
        if not request.is_secure or request.headers.get("Origin") != origin:
            return jsonify(error="Open the purchase page in this app before saving."), 403
        if writing:
            expected = session.get("business_intake_csrf")
            provided = request.headers.get("X-CSRF-Token", "")
            if not isinstance(expected, str) or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("ascii")):
                return jsonify(error="Reload the purchase page, then review again."), 403
        return None

    @app.get("/api/intake/config")
    def intake_config():
        if request.args:
            return jsonify(error="Configuration takes no parameters."), 400
        return jsonify(enabled=inventory is not None, mode=intake_mode)

    def intake_sources():
        return ranked_purchase_sources(purchase_sources() if purchase_sources else {}, inventory.purchase_source_counts())

    @app.get("/api/intake/sources")
    def purchase_source_options():
        if inventory is None:
            return jsonify(error="Purchase intake is unavailable."), 503
        try:
            sources = intake_sources()
        except Exception as exc:
            app.logger.warning("Purchase sources read failed (%s)", type(exc).__name__)
            sources = ranked_purchase_sources({}, {})
        return jsonify(purchase_sources=sources)

    @app.get("/api/inventory")
    def inventory_list():
        if inventory is None:
            return jsonify(error="Inventory testing is disabled. Open the protected phone preview."), 503
        try:
            sources = intake_sources()
            extra = {"csrf_token": business_intake_csrf()} if intake_mode == "business" else {}
            return jsonify(units=inventory.phone_units(), mode=intake_mode, currency="CAD",
                           purchase_sources=sources, **extra)
        except Exception as exc:
            app.logger.warning("Inventory read failed (%s)", type(exc).__name__)
            return jsonify(error="Could not read test inventory. Retry without starting a new purchase."), 503

    def purchase_body(batch):
        if request.content_length is None or request.content_length > (196_608 if batch else 16_384):
            raise ValueError("Purchase request is too large." if batch else "Send one purchase of up to 20 identical pairs.")
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise ValueError("Send a reviewed purchase as JSON.")
        return body

    @app.post("/api/intake/batch/sizes")
    def batch_catalog_sizes():
        rejected = check_scan_request()
        if rejected is not None:
            return rejected
        if not batch_intake_enabled or market_search is None:
            return jsonify(error="Catalog sizes are unavailable."), 503
        if request.content_length is None or request.content_length > 256:
            return jsonify(error="Choose one scanned box."), 400
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"gtin"} or not valid_gtin(body.get("gtin")):
            return jsonify(error="Choose one scanned box."), 400
        try:
            deadline = time.monotonic() + 12
            match = (catalog.lookup(body["gtin"], deadline=deadline) if isinstance(catalog, StockxCatalog)
                     else catalog.lookup(body["gtin"]))
            if match.get("status") != "matched" or not isinstance(match.get("product"), dict):
                return jsonify(error="This box has no confirmed catalog match."), 404
            return jsonify(**market_search.catalog_sizes(match["product"], deadline=deadline))
        except (CatalogError, MarketHistoryError):
            return jsonify(error="Catalog sizes are unavailable."), 503
        except Exception as exc:
            app.logger.warning("Batch catalog sizes failed (%s)", type(exc).__name__)
            return jsonify(error="Catalog sizes are unavailable."), 503

    @app.post("/api/intake/<action>")
    @app.post("/api/intake/batch/<action>", defaults={"batch": True})
    def intake(action, batch=False):
        rejected = check_scan_request()
        if rejected is not None:
            return rejected
        if inventory is None:
            return jsonify(error="Inventory testing is disabled. Open the protected phone preview."), 503
        if action not in {"review", "confirm"}:
            return jsonify(error="Unknown intake action."), 404
        rejected = check_business_intake(writing=action == "confirm")
        if rejected is not None:
            return rejected
        from services.phone_inventory import normalize_batch, normalize_purchase, fingerprint, IntakeConflict
        normalize = normalize_batch if batch else normalize_purchase
        try:
            body = purchase_body(batch)
            if action == "review":
                purchase = normalize(body)
                result = inventory.review(purchase)
                result["review_token"] = review_signer.dumps({
                    "purchase": fingerprint(purchase), "snapshot": result.pop("snapshot"),
                })
                if intake_mode == "business":
                    result["csrf_token"] = business_intake_csrf()
                return jsonify(result)
            if set(body) != {"purchase", "review_token", "acknowledge_duplicates"} or not isinstance(body["acknowledge_duplicates"], bool):
                raise ValueError("Review the purchase before confirming it.")
            purchase = normalize(body["purchase"])
            if not isinstance(body["review_token"], str) or len(body["review_token"]) > 2048:
                raise ValueError("Review the purchase again before saving.")
            try:
                reviewed = review_signer.loads(body["review_token"], max_age=600)
            except BadData:
                raise IntakeConflict("Review expired or the server restarted. Review again using this same purchase.") from None
            if reviewed["purchase"] != fingerprint(purchase):
                raise IntakeConflict("Purchase details changed after review. Review again before saving.")
            ids, created = inventory.confirm(purchase, reviewed["snapshot"],
                                            acknowledge_duplicates=body["acknowledge_duplicates"])
            extra = {}
            if intake_mode == "business" or batch:
                try:
                    extra["sheet"] = inventory.sheet_sync_states(ids)
                except Exception as exc:
                    # The units are saved; only the Sheet state is unknown here.
                    app.logger.warning("Sheet state read failed (%s)", type(exc).__name__)
                    extra["sheet"] = None
            return jsonify(inventory_ids=ids, created=created, mode=intake_mode, **extra), 201 if created else 200
        except IntakeConflict as exc:
            return jsonify(error=str(exc)), 409
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception as exc:
            app.logger.warning("Inventory intake failed (%s)", type(exc).__name__)
            return jsonify(error="Could not finish saving. Keep this purchase and review again to check its original request ID."), 503

    @app.post("/api/lookup")
    def lookup():
        rejected = check_scan_request()
        if rejected is not None:
            return rejected
        if request.content_length is None or request.content_length > 1024:
            return jsonify(error="Send one barcode at a time."), 400
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"gtin"} or not valid_gtin(body.get("gtin")):
            return jsonify(error="Send one checksum-valid barcode using digits only."), 400
        try:
            return jsonify(catalog.lookup(body["gtin"]))
        except CatalogError as exc:
            return jsonify(error=str(exc)), exc.status
        except Exception as exc:
            # Never send/log raw provider errors, HTTP headers, or credentials.
            app.logger.warning("Catalog lookup failed (%s)", type(exc).__name__)
            return jsonify(error="The catalog lookup could not finish. Retry without changing the barcode."), 502

    @app.post("/api/market")
    def seller_market():
        market_deadline = time.monotonic() + 26
        rejected = check_scan_request()
        if rejected is not None:
            return rejected
        if request.content_length is None or request.content_length > 1024:
            return jsonify(error="Send one barcode and market scope at a time."), 400
        body = request.get_json(silent=True)
        if (not isinstance(body, dict) or set(body) != {"gtin", "scope"}
                or not valid_gtin(body.get("gtin")) or not isinstance(body.get("scope"), str)
                or body["scope"] not in {"product", "size"}):
            return jsonify(error="Send a valid barcode and choose product or size market data."), 400
        if market is None:
            return jsonify(error="Recent sales need the StockX browser connection on your PC. Live prices load separately."), 503
        try:
            if isinstance(catalog, StockxCatalog):
                match = catalog.lookup(body["gtin"], deadline=market_deadline)
            else:
                match = catalog.lookup(body["gtin"])
            if match.get("status") != "matched" or not isinstance(match.get("product"), dict):
                return jsonify(error="Confirm the barcode's product match before requesting market data."), 422
            report = market.lookup(match["product"], body["scope"], deadline=market_deadline)
            return jsonify(gtin=body["gtin"], **report)
        except CatalogError as exc:
            return jsonify(error=str(exc)), exc.status
        except MarketHistoryError as exc:
            # 503, not 502: Cloudflare replaces 502 bodies with its own HTML page.
            return jsonify(error=str(exc)), 503
        except Exception as exc:
            app.logger.warning("Seller-market lookup failed (%s)", type(exc).__name__)
            return jsonify(error="Seller market data could not be read. The barcode match is still usable; retry shortly."), 503

    @app.post("/api/market/live")
    def live_market_prices():
        # Live ask/bid/Flex/Beat US for the scanned size; absent unless injected.
        rejected = check_scan_request()
        if rejected is not None:
            return rejected
        if live_prices is None:
            return jsonify(error="Not found."), 404
        if request.content_length is None or request.content_length > 256:
            return jsonify(error="Send one barcode."), 400
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"gtin"} or not valid_gtin(body.get("gtin")):
            return jsonify(error="Send one valid barcode."), 400
        try:
            match = catalog.lookup(body["gtin"])
            product = match.get("product") if match.get("status") == "matched" else None
            if not isinstance(product, dict) or not product.get("product_id") or not product.get("variant_id"):
                return jsonify(error="Confirm the barcode's product match first."), 422
            return jsonify(gtin=body["gtin"], **live_prices.read(product["product_id"], product["variant_id"]))
        except CatalogError as exc:
            return jsonify(error=str(exc)), exc.status
        except Exception as exc:
            app.logger.warning("Live price lookup failed (%s)", type(exc).__name__)
            return jsonify(error="Live prices unavailable."), 503

    @app.post("/api/decode")
    def decode():
        rejected = check_scan_request()
        if rejected is not None:
            return rejected

        image_bytes = request.get_data()
        try:
            mime_type = validate_image_bytes(
                image_bytes, content_type=request.content_type,
                max_bytes=MAX_IMAGE_BYTES,
            )
            image = decode_oriented_image(image_bytes)
            height, width = image.shape[:2]
            if width * height > MAX_IMAGE_PIXELS:
                raise ImageValidationError("Use an image smaller than 20 megapixels.")
            results = decode_barcodes([
                ImageVariant("original", image_bytes, mime_type, width, height),
            ])
        except ImageValidationError as exc:
            return jsonify(error=str(exc)), 400
        except cv2.error:
            return jsonify(error="The image could not be decoded. Try a new photo."), 400

        codes = {}
        for result in results:
            if result.format == "QRCODE" or not result.valid_checksum or not result.gtin:
                continue
            key = result.gtin.zfill(14)
            codes.setdefault(key, {
                "gtin": result.gtin, "format": result.format, "key": key,
            })
        return jsonify(codes=list(codes.values()))

    @app.errorhandler(413)
    def too_large(_error):
        return jsonify(error="Image too large. Maximum upload is 4 MiB."), 413

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--cert", type=Path, help="Trusted HTTPS certificate")
    parser.add_argument("--key", type=Path, help="HTTPS private key (keep local)")
    args = parser.parse_args()
    if bool(args.cert) != bool(args.key):
        parser.error("Supply both --cert and --key.")
    for path in (args.cert, args.key):
        if path is not None and not path.is_file():
            parser.error(f"Certificate/key file does not exist: {path}")
    tls = (str(args.cert), str(args.key)) if args.cert else None
    print("Phone prototype with read-only catalog lookup. No inventory, listings, Sheets, or database writes.")
    if not tls:
        print("Live camera works on localhost; an iPhone LAN URL needs trusted HTTPS.")
    create_app().run(
        host=args.host, port=args.port, ssl_context=tls,
        debug=False, use_reloader=False,
    )


if __name__ == "__main__":
    main()
