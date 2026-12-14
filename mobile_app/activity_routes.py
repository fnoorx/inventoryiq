"""Activity history, attention count and owner review routes."""

import hmac
import secrets
import time

from flask import jsonify, request, session

from mobile_app.activity import ActivityUnavailable
from mobile_app.activity_attention import ActivityNotFound, ActivityReviewer, describe_event, order_sync_issues
from mobile_app.rehearsal_route_access import workflow_access, workflow_owner


def register_activity_routes(app, *, browser=None, reviewer=None, inventory_browser=None,
                             action_features=(), direct_sales_enabled=False, workflow_scope="isolated_test"):
    if reviewer is not None and not isinstance(reviewer, ActivityReviewer):
        raise ValueError("Supply an explicit Activity reviewer.")

    def sale_owner():
        if direct_sales_enabled and workflow_access(app, workflow_scope, "direct_sales_csrf") is None:
            return workflow_owner(workflow_scope)
        return None

    def write_access():
        # Business sign-in uses its exact public origin; the isolated preview
        # uses its password session over HTTPS. Both need a per-session CSRF token.
        origin = app.extensions.get("business_auth_origin")
        if origin:
            if not session.get("business_user") or session.get("business_until", 0) <= time.time():
                return jsonify(error="Sign in to review Activity."), 401
        else:
            authenticated_at = session.get("authenticated_at")
            if (not isinstance(authenticated_at, (int, float))
                    or not 0 <= time.time() - authenticated_at < 12 * 60 * 60):
                return jsonify(error="Sign in to review Activity."), 401
            origin = request.host_url.rstrip("/")
            if not request.is_secure:
                return jsonify(error="Review Activity from this app."), 403
        if (request.headers.get("X-Scan-Request") != "1"
                or request.headers.get("Sec-Fetch-Site") == "cross-site"
                or request.headers.get("Origin") != origin):
            return jsonify(error="Review Activity from this app."), 403
        expected, provided = session.get("activity_review_csrf"), request.headers.get("X-CSRF-Token", "")
        if not isinstance(expected, str) or not hmac.compare_digest(
                provided.encode("utf-8"), expected.encode("ascii")):
            return jsonify(error="Reload Activity before reviewing an item."), 403

    @app.get("/api/activity")
    def activity_list():
        if browser is None:
            return jsonify(error="Activity history is not configured on this server."), 503
        if (set(request.args) - {"after", "limit", "view", "routine", "event"}
                or any(len(request.args.getlist(key)) != 1 for key in request.args)
                or ("event" in request.args and (len(request.args) != 1 or not request.args["event"]))
                or request.args.get("routine", "1") not in {"0", "1"}):
            return jsonify(error="Invalid activity search parameters."), 400
        try:
            result = browser.browse(
                after=request.args.get("after", ""), limit=int(request.args.get("limit", "25")),
                view=request.args.get("view", "all"), include_routine=request.args.get("routine", "1") == "1",
                event=request.args.get("event", ""), action_features=action_features, sale_owner=sale_owner(),
            )
            result["events"] = [describe_event(event) for event in result["events"]]
            # Enrich from current inventory only; old event records remain unchanged.
            products = {}
            if inventory_browser is not None:
                ids = list(dict.fromkeys(item for event in result["events"] for item in event["inventory_ids"]))[:100]
                for inventory_id in ids:
                    try:
                        unit = inventory_browser.detail(inventory_id)
                        if unit:
                            products[inventory_id] = {key: unit.get(key) for key in ("product_name", "style_code", "size")}
                    except Exception:
                        pass  # Activity stays available if inventory cannot be read.
            for event in result["events"]:
                event["products"] = {item: products[item] for item in event["inventory_ids"] if item in products}
                if "stockx_order_review" in action_features and event["needs_attention"]:
                    orders, _ = order_sync_issues(event)
                    if orders:
                        event["stockx_orders"] = list(orders)
            return jsonify(**result)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except ActivityUnavailable as exc:
            return jsonify(error=str(exc)), 503
        except Exception as exc:
            app.logger.warning("Activity browse failed (%s)", type(exc).__name__)
            return jsonify(error="Could not read activity history. Retry shortly."), 503

    @app.get("/api/activity/attention")
    def activity_attention():
        if browser is None:
            return jsonify(error="Activity history is not configured on this server."), 503
        if request.args:
            return jsonify(error="Attention count takes no parameters."), 400
        try:
            result = browser.counts(action_features=action_features, sale_owner=sale_owner())
        except ActivityUnavailable as exc:
            return jsonify(error=str(exc)), 503
        except Exception as exc:
            app.logger.warning("Activity count failed (%s)", type(exc).__name__)
            return jsonify(error="Could not read activity history. Retry shortly."), 503
        result["review_enabled"] = reviewer is not None
        if reviewer is not None:
            if "activity_review_csrf" not in session:
                session["activity_review_csrf"] = secrets.token_urlsafe(32)
            result["csrf_token"] = session["activity_review_csrf"]
        return jsonify(**result)

    @app.post("/api/activity/<int:event_id>/review")
    def activity_review(event_id):
        rejected = write_access()
        if rejected is not None:
            return rejected
        if reviewer is None:
            return jsonify(error="Reviewing Activity is not enabled on this server."), 503
        if (request.args or request.content_length is None or request.content_length > 100
                or not request.is_json or request.get_json(silent=True) != {}):
            return jsonify(error="Send an empty review request."), 400
        try:
            if browser is not None and 1 <= event_id <= 9_007_199_254_740_991:
                rows = browser.browse(event=str(event_id), action_features=action_features, sale_owner=sale_owner())["events"]
                if rows and (rows[0].get("attention_action") or {}).get("requires_resolution"):
                    return jsonify(error="Complete the task or verify its outcome before clearing it."), 409
            return jsonify(**reviewer.mark_reviewed(event_id))
        except ActivityNotFound as exc:
            return jsonify(error=str(exc)), 404
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception as exc:
            app.logger.warning("Activity review failed (%s)", type(exc).__name__)
            return jsonify(error="Could not save the review. Nothing was changed; retry."), 503
