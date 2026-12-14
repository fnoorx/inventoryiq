"""Rehearsal-only HTTP boundary for copied-data sync resolution."""
import secrets

from flask import jsonify, request, session

from mobile_app.rehearsal_route_access import workflow_access, workflow_owner
from mobile_app.sync_resolution import SyncResolution


def register_sync_resolution(app, *, controller=None, scope='business_rehearsal'):
    if scope != 'business_rehearsal' or (controller is not None and type(controller) is not SyncResolution):
        raise ValueError('Sync resolution is available only with the explicit rehearsal controller.')
    csrf_key = 'sync_resolution_csrf'

    def access(writing=False):
        return workflow_access(app, scope, csrf_key, writing=writing)

    def disabled():
        return jsonify(error='Sync resolution is unavailable.'), 503

    @app.get('/api/sync-resolution/config')
    def sync_resolution_config():
        denied = access()
        if denied is not None:
            return denied
        if request.args:
            return jsonify(error='Configuration takes no parameters.'), 400
        if controller is None:
            return jsonify(enabled=False)
        session.setdefault(csrf_key, secrets.token_urlsafe(32))
        return jsonify(enabled=True, scope=scope, csrf_token=session[csrf_key])

    @app.get('/api/sync-resolution/inspect/<inventory_id>')
    def sync_resolution_inspect(inventory_id):
        denied = access()
        if denied is not None:
            return denied
        if controller is None:
            return disabled()
        if request.args:
            return jsonify(error='Inspection takes no parameters.'), 400
        try:
            return jsonify(**controller.inspect(owner=workflow_owner(scope), inventory_id=inventory_id))
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error='Comparison is unavailable.'), 503

    def body(expected):
        if request.args or not request.is_json or request.content_length is None or request.content_length > 16000:
            return None
        data = request.get_json(silent=True)
        return data if isinstance(data, dict) and set(data) == expected and data.get('scope') == scope else None

    @app.post('/api/sync-resolution/review')
    def sync_resolution_review():
        denied = access(writing=True)
        if denied is not None:
            return denied
        if controller is None:
            return disabled()
        data = body({'scope', 'inventory_id', 'choices'})
        if data is None:
            return jsonify(error='Choose fields to review.'), 400
        try:
            return jsonify(**controller.review(owner=workflow_owner(scope), inventory_id=data['inventory_id'], choices=data['choices']))
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error='Review is unavailable.'), 503

    @app.post('/api/sync-resolution/confirm')
    def sync_resolution_confirm():
        denied = access(writing=True)
        if denied is not None:
            return denied
        if controller is None:
            return disabled()
        data = body({'scope', 'request_id', 'review_token', 'acknowledge_listing_risk'})
        if data is None or type(data['acknowledge_listing_risk']) is not bool:
            return jsonify(error='Confirm a reviewed comparison.'), 400
        try:
            return jsonify(**controller.confirm(owner=workflow_owner(scope), request_id=data['request_id'],
                review_token=data['review_token'], acknowledge_listing_risk=data['acknowledge_listing_risk']))
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error='The outcome is uncertain. Check request status.'), 503

    @app.get('/api/sync-resolution/requests/<request_id>')
    def sync_resolution_status(request_id):
        denied = access()
        if denied is not None:
            return denied
        if controller is None:
            return disabled()
        if request.args:
            return jsonify(error='Status takes no parameters.'), 400
        try:
            result = controller.status(owner=workflow_owner(scope), request_id=request_id)
        except ValueError:
            result = None
        except Exception:
            return jsonify(error='Request status is unavailable.'), 503
        return jsonify(**result) if result is not None else (jsonify(error='Request not found.'), 404)
