"""Protected, isolated-physical receiving routes by inventory ID."""

from functools import partial

from flask import request

from mobile_app.rehearsal_route_access import (
    workflow_access, workflow_body, workflow_config, workflow_json, workflow_owner,
)


def register_receiving(app, *, controller=None, scope="isolated_test"):
    if controller is not None:
        from mobile_app.isolated_receiving import IsolatedReceiving
        if not isinstance(controller, IsolatedReceiving):
            raise ValueError("Supply an explicit isolated receiving controller.")

    jsonify = partial(workflow_json, scope)

    def access(writing=False):
        return workflow_access(app, scope, "receiving_csrf", writing)

    body = partial(workflow_body, scope)

    @app.get("/api/receiving/config")
    def receiving_config():
        return workflow_config(app, scope, "receiving_csrf", enabled=controller is not None)

    @app.post("/api/receiving/review")
    def receiving_review():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Receiving is disabled."), 503
        value = body({"scope", "inventory_id"}, 160)
        if value is None:
            return jsonify(error="Review one exact inventory ID."), 400
        try:
            return jsonify(**controller.review(owner=workflow_owner(scope), inventory_id=value["inventory_id"]))
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error="Receiving review is unavailable."), 503

    @app.post("/api/receiving/confirm")
    def receiving_confirm():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Receiving is disabled."), 503
        value = body({"scope", "inventory_id", "request_id", "review_token",
                      "physical_possession"}, 2000)
        if value is None:
            return jsonify(error="Confirm one reviewed physical pair."), 400
        try:
            return jsonify(**controller.confirm(
                owner=workflow_owner(scope), inventory_id=value["inventory_id"],
                request_id=value["request_id"], review_token=value["review_token"],
                physical_possession=value["physical_possession"])), 201
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error="Receiving outcome is uncertain. Check the request first."), 503

    @app.get("/api/receiving/requests/<request_id>")
    def receiving_request_status(request_id):
        rejected = access()
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Receiving is disabled."), 503
        if request.args:
            return jsonify(error="Request status takes no parameters."), 400
        try:
            saved = controller.get_by_request_id(owner=workflow_owner(scope), request_id=request_id)
        except ValueError:
            return jsonify(error="Invalid request ID."), 400
        except Exception:
            return jsonify(error="Receiving request status is unavailable."), 503
        if saved is None:
            return jsonify(error="Receiving request has not been saved."), 404
        return jsonify(**saved)

    @app.post("/api/receiving/sheet-retry/review")
    def receiving_sheet_retry_review():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Receiving is disabled."), 503
        value = body({"scope", "inventory_id"}, 160)
        if value is None:
            return jsonify(error="Review one exact inventory ID for Sheet retry."), 400
        try:
            return jsonify(**controller.review_sheet_retry(owner=workflow_owner(scope),
                                                           inventory_id=value["inventory_id"]))
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error="Receiving Sheet retry review is unavailable."), 503

    @app.post("/api/receiving/sheet-retry/confirm")
    def receiving_sheet_retry_confirm():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Receiving is disabled."), 503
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
            return jsonify(error="Receiving Sheet retry outcome is uncertain. Check the request first."), 503

    @app.get("/api/receiving/sheet-retry/requests/<request_id>")
    def receiving_sheet_retry_status(request_id):
        rejected = access()
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Receiving is disabled."), 503
        if request.args:
            return jsonify(error="Request status takes no parameters."), 400
        try:
            saved = controller.get_sheet_retry_by_request_id(owner=workflow_owner(scope), request_id=request_id)
        except ValueError:
            return jsonify(error="Invalid request ID."), 400
        except Exception:
            return jsonify(error="Receiving Sheet retry status is unavailable."), 503
        if saved is None:
            return jsonify(error="Receiving Sheet retry request has not been saved."), 404
        return jsonify(**saved)
