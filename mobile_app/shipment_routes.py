"""Authenticated, isolated-shipment review and confirmation routes."""

from functools import partial

from flask import request

from mobile_app.rehearsal_route_access import (
    workflow_access, workflow_body, workflow_config, workflow_json, workflow_owner,
)
from mobile_app.shipping_preview import ShippingRequest
from mobile_app.shipments import IsolatedShipments

KEYS = {"inventory_id", "sale_id", "carton_id", "state", "carrier", "service", "tracking"}


def register_shipments(app, *, controller=None, scope="isolated_test"):
    if controller is not None and not isinstance(controller, IsolatedShipments):
        raise ValueError("Supply an explicit isolated shipment controller.")

    jsonify = partial(workflow_json, scope)

    def access(writing=False):
        return workflow_access(app, scope, "shipments_csrf", writing)

    def body(keys):
        value = workflow_body(scope, keys, 3200)
        if value is None:
            return None
        shipment = value.get("shipment")
        if not isinstance(shipment, dict) or set(shipment) != KEYS:
            return None
        return value

    @app.get("/api/shipments/config")
    def shipment_config():
        return workflow_config(app, scope, "shipments_csrf", enabled=controller is not None)

    @app.get("/api/shipments")
    def shipment_search():
        rejected = access()
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Shipments are disabled."), 503
        query = request.args.get("query", "")
        offset = request.args.get("offset", "0")
        if (set(request.args) - {"query", "offset"} or any(len(v) != 1 for _, v in request.args.lists())
                or len(query) > 200 or len(query.split()) > 20
                or not offset.isascii() or not offset.isdigit() or len(offset) > 7
                or "\x00" in query):
            return jsonify(error="Use a shipment ID, carton or product name."), 400
        try:
            return jsonify(**controller.search(owner=workflow_owner(scope), query=query, offset=int(offset)))
        except Exception:
            return jsonify(error="Couldn't load shipments."), 503

    @app.post("/api/shipments/review")
    @app.post("/api/shipments/confirm")
    def shipment_action():
        rejected = access(True)
        if rejected is not None: return rejected
        if controller is None: return jsonify(error="Shipments are disabled."), 503
        confirming = request.path.endswith("/confirm")
        value = body({"scope", "shipment", "request_id", "review_token"} if confirming else {"scope", "shipment"})
        if value is None: return jsonify(error="Supply one shipment."), 400
        try:
            shipment = ShippingRequest(**value["shipment"])
            if confirming:
                result = controller.confirm(owner=workflow_owner(scope), shipment=shipment, request_id=value["request_id"], review_token=value["review_token"])
            else:
                result = controller.review(owner=workflow_owner(scope), shipment=shipment)
            return jsonify(**result), 201 if confirming else 200
        except ValueError as exc: return jsonify(error=str(exc)), 409
        except Exception: return jsonify(error="Shipment outcome is unavailable. Check the request before retrying."), 503

    @app.get("/api/shipments/sales/<sale_id>")
    def shipment_sale_context(sale_id):
        rejected = access()
        if rejected is not None: return rejected
        if controller is None: return jsonify(error="Shipments are disabled."), 503
        if request.args: return jsonify(error="Use an exact sale ID."), 400
        try: result = controller.sale_context(owner=workflow_owner(scope), sale_id=sale_id)
        except ValueError: return jsonify(error="Use an exact sale ID."), 400
        except Exception: return jsonify(error="Couldn't load the sale and carton."), 503
        if result is None: return jsonify(error="Sale not found."), 404
        return jsonify(**result)

    @app.get("/api/shipments/requests/<request_id>")
    def shipment_status(request_id):
        rejected = access()
        if rejected is not None: return rejected
        if controller is None: return jsonify(error="Shipments are disabled."), 503
        if request.args: return jsonify(error="Request status takes no parameters."), 400
        try: result = controller.get_by_request_id(owner=workflow_owner(scope), request_id=request_id)
        except ValueError: return jsonify(error="Invalid request ID."), 400
        except Exception: return jsonify(error="Shipment status unavailable."), 503
        if result is None: return jsonify(error="Shipment request not found."), 404
        return jsonify(**result)


    @app.post("/api/shipments/<shipment_id>/update/review")
    @app.post("/api/shipments/<shipment_id>/update/confirm")
    def shipment_update(shipment_id):
        rejected = access(True)
        if rejected is not None: return rejected
        if controller is None: return jsonify(error="Shipments are disabled."), 503
        confirming = request.path.endswith("/confirm")
        value = body({"scope", "shipment", "request_id", "review_token"} if confirming else {"scope", "shipment"})
        field_review = {}
        if value is None and not confirming:
            value = body({"scope", "shipment", "field", "expected_value"})
            if value is not None and isinstance(value["field"], str) and (
                    value["expected_value"] is None or isinstance(value["expected_value"], str)):
                field_review = {"field": value["field"], "expected_value": value["expected_value"]}
            else:
                value = None
        if value is None: return jsonify(error="Supply one reviewed shipment update."), 400
        try:
            shipment = ShippingRequest(**value["shipment"])
            if confirming:
                result = controller.confirm_update(owner=workflow_owner(scope), shipment_id=shipment_id, shipment=shipment,
                    request_id=value["request_id"], review_token=value["review_token"])
            else:
                result = controller.review_update(owner=workflow_owner(scope), shipment_id=shipment_id, shipment=shipment, **field_review)
            return jsonify(**result), 201 if confirming else 200
        except ValueError as exc: return jsonify(error=str(exc)), 409
        except Exception: return jsonify(error="Shipment update unavailable. Check the request before retrying."), 503

    @app.get("/api/shipments/update/requests/<request_id>")
    def shipment_update_status(request_id):
        rejected = access()
        if rejected is not None: return rejected
        if controller is None: return jsonify(error="Shipments are disabled."), 503
        if request.args: return jsonify(error="Request status takes no parameters."), 400
        try: result = controller.get_update_request(owner=workflow_owner(scope), request_id=request_id)
        except ValueError: return jsonify(error="Invalid request ID."), 400
        except Exception: return jsonify(error="Shipment update status unavailable."), 503
        if result is None: return jsonify(error="Shipment update request not found."), 404
        return jsonify(**result)
