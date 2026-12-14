"""Authenticated, isolated-direct sale review and confirmation routes."""

from functools import partial

from flask import request

from mobile_app.direct_sale_preview import DirectSaleRequest
from mobile_app.rehearsal_route_access import (
    workflow_access, workflow_body, workflow_config, workflow_json, workflow_owner,
)


SALE_KEYS = frozenset({
    "inventory_id", "sold_at", "item_price", "net_received", "platform_fee",
    "processing_fee", "shipping_charged", "postage_paid", "sales_tax", "currency",
})


def register_direct_sales(app, *, controller=None, scope="isolated_test"):
    if controller is not None:
        from mobile_app.direct_sales import IsolatedDirectSales
        if not isinstance(controller, IsolatedDirectSales):
            raise ValueError("Supply an explicit isolated direct-sale controller.")

    jsonify = partial(workflow_json, scope)

    def access(writing=False):
        return workflow_access(app, scope, "direct_sales_csrf", writing)

    body = partial(workflow_body, scope)

    def sale_request(value):
        sale = value.get("sale")
        if not isinstance(sale, dict) or set(sale) != SALE_KEYS:
            raise ValueError("Review one direct sale without buyer details.")
        return DirectSaleRequest(**sale)

    @app.get("/api/direct-sales/config")
    def direct_sales_config():
        return workflow_config(app, scope, "direct_sales_csrf", enabled=controller is not None)

    @app.post("/api/direct-sales/review")
    def direct_sale_review():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Direct sales are disabled."), 503
        value = body({"scope", "sale"}, 1800)
        if value is None:
            return jsonify(error="Review one direct sale."), 400
        try:
            return jsonify(**controller.review(owner=workflow_owner(scope), sale=sale_request(value)))
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error="Direct-sale review is unavailable."), 503

    @app.post("/api/direct-sales/confirm")
    def direct_sale_confirm():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Direct sales are disabled."), 503
        value = body({"scope", "sale", "request_id", "review_token"}, 3200)
        if value is None:
            return jsonify(error="Confirm one reviewed direct sale."), 400
        try:
            return jsonify(**controller.confirm(
                owner=workflow_owner(scope), sale=sale_request(value), request_id=value["request_id"],
                review_token=value["review_token"])), 201
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error="Sale outcome is uncertain. Check the request before retrying."), 503

    @app.get("/api/direct-sales/requests/<request_id>")
    def direct_sale_request_status(request_id):
        rejected = access()
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Direct sales are disabled."), 503
        if request.args:
            return jsonify(error="Request status takes no parameters."), 400
        try:
            saved = controller.get_by_request_id(owner=workflow_owner(scope), request_id=request_id)
        except ValueError:
            return jsonify(error="Invalid request ID."), 400
        except Exception:
            return jsonify(error="Request status is unavailable."), 503
        if saved is None:
            return jsonify(error="Sale request has not been saved."), 404
        return jsonify(**saved)

    @app.post("/api/direct-sales/sheet-retry/review")
    def direct_sale_sheet_retry_review():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Direct sales are disabled."), 503
        value = body({"scope", "inventory_id"}, 160)
        if value is None:
            return jsonify(error="Review one exact inventory ID for Sheet retry."), 400
        try:
            return jsonify(**controller.review_sheet_retry(owner=workflow_owner(scope),
                                                           inventory_id=value["inventory_id"]))
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error="Test Sheet retry review is unavailable."), 503

    @app.post("/api/direct-sales/sheet-retry/confirm")
    def direct_sale_sheet_retry_confirm():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Direct sales are disabled."), 503
        value = body({"scope", "inventory_id", "request_id", "review_token"}, 2200)
        if value is None:
            return jsonify(error="Confirm one reviewed Sheet retry."), 400
        try:
            return jsonify(**controller.confirm_sheet_retry(
                owner=workflow_owner(scope), inventory_id=value["inventory_id"],
                request_id=value["request_id"], review_token=value["review_token"])), 201
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error="Test Sheet retry outcome is uncertain. Check the request first."), 503

    @app.get("/api/direct-sales/sheet-retry/requests/<request_id>")
    def direct_sale_sheet_retry_status(request_id):
        rejected = access()
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Direct sales are disabled."), 503
        if request.args:
            return jsonify(error="Request status takes no parameters."), 400
        try:
            saved = controller.get_sheet_retry_by_request_id(owner=workflow_owner(scope), request_id=request_id)
        except ValueError:
            return jsonify(error="Invalid request ID."), 400
        except Exception:
            return jsonify(error="Test Sheet retry status is unavailable."), 503
        if saved is None:
            return jsonify(error="Test Sheet retry request has not been saved."), 404
        return jsonify(**saved)


    @app.get("/api/direct-sales/sales/<sale_id>")
    @app.get("/api/direct-sales/pairs/<inventory_id>")
    def direct_sale_context(sale_id=None, inventory_id=None):
        rejected = access()
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Direct sales are disabled."), 503
        if request.args:
            return jsonify(error="Open one exact sale."), 400
        try:
            sale = controller.sale_context(owner=workflow_owner(scope), sale_id=sale_id, inventory_id=inventory_id)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception:
            return jsonify(error="The saved sale is unavailable."), 503
        if sale is None:
            return jsonify(error="No saved direct sale found."), 404
        return jsonify(scope=scope, **sale)

    @app.get("/api/direct-sales/awaiting-payout")
    def direct_sales_awaiting_payout():
        rejected = access()
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Direct sales are disabled."), 503
        if request.args:
            return jsonify(error="Payout list takes no parameters."), 400
        try:
            return jsonify(scope=scope, sales=controller.awaiting_payouts(owner=workflow_owner(scope)))
        except Exception:
            return jsonify(error="The payout list is unavailable."), 503

    @app.post("/api/direct-sales/net/review")
    @app.post("/api/direct-sales/net/confirm")
    def direct_sale_net_action():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Direct sales are disabled."), 503
        confirming = request.path.endswith("/confirm")
        keys = {"scope", "inventory_id", "net_received"}
        if confirming:
            keys |= {"request_id", "review_token"}
        value = body(keys, 2200, optional={"sale_id"})
        if value is None:
            return jsonify(error="Review one exact sale net."), 400
        try:
            args = {"owner": workflow_owner(scope), "inventory_id": value["inventory_id"], "net_received": value["net_received"]}
            if "sale_id" in value:
                if not isinstance(value["sale_id"], str):
                    raise ValueError("Open one exact sale.")
                args["sale_id"] = value["sale_id"]
            if confirming:
                result = controller.confirm_net(**args, request_id=value["request_id"], review_token=value["review_token"])
            else:
                result = controller.review_net(**args)
            return jsonify(**result), 201 if confirming else 200
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error="Net completion is unavailable. Check the sale before retrying."), 503


    @app.get("/api/direct-sales/net/requests/<request_id>")
    def direct_sale_net_status(request_id):
        rejected = access()
        if rejected is not None: return rejected
        if controller is None: return jsonify(error="Direct sales are disabled."), 503
        if request.args: return jsonify(error="Request status takes no parameters."), 400
        try: result = controller.get_net_request(owner=workflow_owner(scope), request_id=request_id)
        except ValueError: return jsonify(error="Invalid request ID."), 400
        except Exception: return jsonify(error="Request status unavailable."), 503
        if result is None: return jsonify(error="Net request not found."), 404
        return jsonify(**result)
