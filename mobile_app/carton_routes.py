"""Carton API with the existing workflow authentication and write guard."""

from functools import partial

from flask import request

from mobile_app.cartons import IsolatedCartonPacking
from mobile_app.rehearsal_route_access import (
    workflow_access, workflow_body, workflow_config, workflow_json, workflow_owner,
)


def register_cartons(app, *, controller=None, scope="isolated_test"):
    if controller is not None and not isinstance(controller, IsolatedCartonPacking):
        raise ValueError("Supply an explicit isolated carton controller.")

    jsonify = partial(workflow_json, scope)

    def access(writing=False):
        return workflow_access(app, scope, "cartons_csrf", writing)

    body = partial(workflow_body, scope)

    @app.get("/api/cartons/config")
    def carton_config():
        return workflow_config(app, scope, "cartons_csrf", enabled=controller is not None)

    @app.get("/api/cartons")
    def carton_list():
        rejected = access()
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Cartons are disabled."), 503
        if request.args:
            return jsonify(error="Carton list takes no parameters."), 400
        try:
            return jsonify(**controller.list(owner=workflow_owner(scope)))
        except Exception:
            return jsonify(error="Cartons are unavailable."), 503

    @app.post("/api/cartons")
    def carton_create():
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Cartons are disabled."), 503
        value = body({"scope", "label", "request_id"}, 300)
        if value is None:
            return jsonify(error="Open one carton."), 400
        try:
            return jsonify(**controller.create(owner=workflow_owner(scope), label=value["label"],
                                               request_id=value["request_id"])), 201
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error="Carton creation is unavailable."), 503

    @app.get("/api/cartons/<carton_id>")
    def carton_detail(carton_id):
        rejected = access()
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Cartons are disabled."), 503
        if request.args:
            return jsonify(error="Carton details take no parameters."), 400
        try:
            return jsonify(**controller.get(owner=workflow_owner(scope), carton_id=carton_id))
        except (KeyError, ValueError):
            return jsonify(error="Carton was not found."), 404
        except Exception:
            return jsonify(error="Carton is unavailable."), 503

    @app.get("/api/cartons/<carton_id>/available-pairs")
    def carton_available_pairs(carton_id):
        rejected = access()
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Cartons are disabled."), 503
        if set(request.args) - {"query", "after"} or any(len(v) != 1 for _, v in request.args.lists()):
            return jsonify(error="Invalid pair search."), 400
        try:
            return jsonify(**controller.available_pairs(
                owner=workflow_owner(scope), carton_id=carton_id,
                query=request.args.get("query", ""), after=request.args.get("after", ""),
            ))
        except KeyError:
            return jsonify(error="Carton was not found."), 404
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception:
            return jsonify(error="Couldn't load available pairs."), 503

    @app.post("/api/cartons/<carton_id>/review")
    def carton_pack_review(carton_id):
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Cartons are disabled."), 503
        value = body({"scope", "inventory_id"}, 150)
        if value is None:
            return jsonify(error="Review one pair."), 400
        try:
            return jsonify(**controller.review_pack(owner=workflow_owner(scope), carton_id=carton_id,
                                                   inventory_id=value["inventory_id"]))
        except KeyError:
            return jsonify(error="Carton or inventory ID was not found."), 404
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error="Pair review is unavailable."), 503

    @app.post("/api/cartons/<carton_id>/pack")
    def carton_pack_confirm(carton_id):
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Cartons are disabled."), 503
        value = body({"scope", "inventory_id", "request_id", "review_token",
                      "physical_pair_confirmed", "fit_confirmed"}, 1600,
                     alternate={"scope", "inventory_id", "request_id"})
        if value is None:
            value = body({"scope", "inventory_id", "request_id", "edit"}, 300)
            if value is not None and value["edit"] is not True:
                value = None
        if value is None:
            return jsonify(error="Choose one pair to pack."), 400
        try:
            return jsonify(**controller.confirm_pack(
                owner=workflow_owner(scope), carton_id=carton_id,
                **{key: value for key, value in value.items() if key != "scope"},
            )), 201
        except KeyError:
            return jsonify(error="Carton or inventory ID was not found."), 404
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error="Packing outcome is uncertain. Check the carton before retrying."), 503

    @app.post("/api/cartons/<carton_id>/seal/review")
    def carton_seal_review(carton_id):
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Cartons are disabled."), 503
        if body({"scope"}, 100) is None:
            return jsonify(error="Review one carton before sealing."), 400
        try:
            return jsonify(**controller.review_seal(owner=workflow_owner(scope), carton_id=carton_id))
        except KeyError:
            return jsonify(error="Carton was not found."), 404
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error="Carton review is unavailable."), 503

    @app.post("/api/cartons/<carton_id>/seal")
    def carton_seal_confirm(carton_id):
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Cartons are disabled."), 503
        value = body({"scope", "request_id", "review_token", "physical_contents_confirmed",
                      "fit_confirmed"}, 4096, alternate={"scope", "request_id", "expected_inventory_ids"})
        if value is None:
            return jsonify(error="Choose one carton and its current contents."), 400
        try:
            result = controller.confirm_seal(
                owner=workflow_owner(scope), carton_id=carton_id,
                **{key: value for key, value in value.items() if key != "scope"},
            )
            return jsonify(**result), 201 if result["created"] else 200
        except KeyError:
            return jsonify(error="Carton was not found."), 404
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error="Carton sealing outcome is uncertain. Check the carton before retrying."), 503

    @app.post("/api/cartons/<carton_id>/remove")
    @app.post("/api/cartons/<carton_id>/delete")
    def carton_remove_or_delete(carton_id):
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Cartons are disabled."), 503
        remove = request.path.endswith("/remove")
        value = body({"scope", "assignment_id"} if remove else {"scope"}, 300,
                     alternate={"scope", "assignment_id", "edit"} if remove else {"scope", "confirmation"})
        if value and (("edit" in value and value["edit"] is not True)
                      or ("confirmation" in value and not isinstance(value["confirmation"], str))):
            value = None
        if value is None:
            return jsonify(error="Choose the exact carton or packed pair."), 400
        owner = workflow_owner(scope)
        try:
            if remove:
                return jsonify(**controller.remove_pair(owner=owner, carton_id=carton_id,
                                                        assignment_id=value["assignment_id"],
                                                        edit=value.get("edit", False)))
            return jsonify(**controller.delete_carton(owner=owner, carton_id=carton_id,
                                                      confirmation=value.get("confirmation")))
        except KeyError:
            return jsonify(error="Carton or packed pair was not found."), 404
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error="Couldn't confirm the change. Refresh and check the carton."), 503

    @app.post("/api/cartons/<carton_id>/rename")
    @app.post("/api/cartons/<carton_id>/ship")
    def carton_rename_or_ship(carton_id):
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Cartons are disabled."), 503
        shipping = request.path.endswith("/ship")
        value = body({"scope", "confirmation"} if shipping else {"scope", "label", "expected_label"}, 1200)
        if value is None:
            return jsonify(error="Choose the exact carton."), 400
        action = controller.ship if shipping else controller.rename
        try:
            return jsonify(**action(owner=workflow_owner(scope), carton_id=carton_id,
                                    **{key: val for key, val in value.items() if key != "scope"}))
        except KeyError:
            return jsonify(error="Carton was not found."), 404
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error="Couldn't confirm the change. Check Cartons and Shipments."), 503
