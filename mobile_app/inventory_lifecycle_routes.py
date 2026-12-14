"""Protected isolated lifecycle API."""
from functools import partial

from flask import request

from mobile_app.rehearsal_route_access import (
    workflow_access, workflow_body, workflow_config, workflow_json, workflow_owner,
)

def register_inventory_lifecycle(app, *, controller=None, scope="isolated_test"):
    from mobile_app.inventory_lifecycle import IsolatedInventoryLifecycle
    if controller is not None and not isinstance(controller, IsolatedInventoryLifecycle):
        raise ValueError('Supply an isolated lifecycle controller.')

    jsonify = partial(workflow_json, scope)

    def access(writing=False):
        return workflow_access(app, scope, "inventory_lifecycle_csrf", writing)

    @app.get('/api/inventory-lifecycle/config')
    def lifecycle_config():
        return workflow_config(app, scope, "inventory_lifecycle_csrf", enabled=controller is not None)

    def post(method, required, optional=frozenset()):
        rejected = access(True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error='Lifecycle is disabled.'), 503
        value = workflow_body(scope, required | {'scope'}, 10000, optional=optional)
        if value is None:
            return jsonify(error='Use a valid lifecycle request.'), 400
        try:
            return jsonify(**getattr(controller, method)(owner=workflow_owner(scope), **{k: value[k] for k in required | optional if k in value}))
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error='Lifecycle action is unavailable. Check request status.'), 503

    @app.post('/api/inventory-lifecycle/recheck')
    def lifecycle_recheck():
        return post('recheck', {'inventory_id'})

    @app.post('/api/inventory-lifecycle/review')
    def lifecycle_review():
        return post('review', {'inventory_id', 'operation'}, {'listing_proof'})

    @app.post('/api/inventory-lifecycle/confirm')
    def lifecycle_confirm():
        return post('confirm', {'inventory_id', 'operation', 'request_id', 'review_token'})

    @app.get('/api/inventory-lifecycle/requests/<request_id>')
    def lifecycle_request(request_id):
        rejected = access()
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error='Lifecycle is disabled.'), 503
        if request.args:
            return jsonify(error='Request status takes no parameters.'), 400
        try:
            result = controller.get_by_request_id(owner=workflow_owner(scope), request_id=request_id)
        except ValueError:
            return jsonify(error='Invalid request ID.'), 400
        except Exception:
            return jsonify(error='Request is unavailable.'), 503
        return (jsonify(**result) if result else (jsonify(error='Request was not saved.'), 404))
