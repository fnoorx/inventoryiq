"""Protected routes for reviewed edits in the isolated preview only."""

from functools import partial

from flask import request

from mobile_app.rehearsal_route_access import (
    workflow_access, workflow_body, workflow_config, workflow_json, workflow_owner,
)

def register_inventory_edits(app, *, controller=None, scope="isolated_test"):
    from mobile_app.inventory_edits import FIELDS, SALE_FIELDS, STATUSES, IsolatedInventoryEdits
    if controller is not None and not isinstance(controller, IsolatedInventoryEdits):
        raise ValueError('Supply an explicit isolated inventory edit controller.')

    jsonify = partial(workflow_json, scope)

    def access(writing=False):
        return workflow_access(app, scope, "inventory_edit_csrf", writing)

    @app.get('/api/inventory-edits/config')
    def inventory_edit_config():
        return workflow_config(app, scope, "inventory_edit_csrf", enabled=controller is not None,
                               fields=sorted(FIELDS), statuses=list(STATUSES), sale_fields=list(SALE_FIELDS))

    def post(keys, method, message, optional=frozenset()):
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error='Inventory editing is disabled.'), 503
        value = workflow_body(scope, keys | {'scope'}, 10000, optional=optional)
        if value is None:
            return jsonify(error=message), 400
        try:
            return jsonify(**getattr(controller, method)(owner=workflow_owner(scope), **{k: value[k] for k in keys | (optional & set(value))}))
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error='Inventory action is unavailable. Check request status.'), 503

    @app.post('/api/inventory-edits/review')
    def inventory_edit_review():
        return post({'inventory_id', 'changes'}, 'review', 'Review one inventory change.')

    @app.post('/api/inventory-edits/confirm')
    def inventory_edit_confirm():
        return post({'inventory_id', 'changes', 'request_id', 'review_token'}, 'confirm', 'Confirm one reviewed change.',
                    optional=frozenset({'acknowledge_unsafe_ask'}))

    @app.post('/api/inventory-edits/undo/review')
    def inventory_edit_undo_review():
        return post({'request_id'}, 'review_undo', 'Review one edit for undo.')

    @app.post('/api/inventory-edits/undo/confirm')
    def inventory_edit_undo_confirm():
        return post({'request_id', 'undo_request_id', 'review_token'}, 'confirm_undo', 'Confirm one reviewed undo.')

    @app.get('/api/inventory-edits/requests/<request_id>')
    def inventory_edit_request(request_id):
        rejected = access()
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error='Inventory editing is disabled.'), 503
        if request.args:
            return jsonify(error='Request status takes no parameters.'), 400
        try:
            result = controller.get_by_request_id(owner=workflow_owner(scope), request_id=request_id)
        except ValueError:
            return jsonify(error='Invalid request ID.'), 400
        except Exception:
            return jsonify(error='Inventory request is unavailable.'), 503
        if result is None:
            return jsonify(error='Inventory request was not saved.'), 404
        return jsonify(**result)
