"""Owner-session routes for one-time local rehearsal price exceptions."""
import secrets
from flask import jsonify, request, session
from mobile_app.rehearsal_route_access import workflow_access, workflow_owner
from services.repricer_exception import RepricerException


def register_repricer_exception(app, *, controller=None, scope='business_rehearsal'):
    if controller is not None and (type(controller) is not RepricerException or scope != 'business_rehearsal'):
        raise ValueError('Use a local rehearsal price exception controller.')

    @app.get('/api/repricer-exception/config')
    def repricer_exception_config():
        rejected = workflow_access(app, scope, 'repricer_exception_csrf')
        if rejected is not None: return rejected
        if request.args: return jsonify(error='Configuration takes no parameters.'), 400
        if controller is None: return jsonify(enabled=False)
        session.setdefault('repricer_exception_csrf', secrets.token_urlsafe(32))
        return jsonify(enabled=True, scope=scope, csrf_token=session['repricer_exception_csrf'])

    def post(keys, method):
        rejected = workflow_access(app, scope, 'repricer_exception_csrf', True)
        if rejected is not None: return rejected
        if controller is None: return jsonify(error='Price exceptions are unavailable.'), 503
        if request.content_length is None or request.content_length > 6000 or not request.is_json or request.args:
            return jsonify(error='Invalid price exception request.'), 400
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != keys | {'scope'} or body.get('scope') != scope:
            return jsonify(error='Invalid price exception request.'), 400
        try:
            return jsonify(**getattr(controller, method)(owner=workflow_owner(scope), **{key: body[key] for key in keys}))
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error='Price exception unavailable. Check the request status before retrying.'), 503

    @app.post('/api/repricer-exception/review')
    def repricer_exception_review():
        return post({'inventory_id', 'proposed_ask'}, 'review')

    @app.post('/api/repricer-exception/confirm')
    def repricer_exception_confirm():
        return post({'request_id', 'review_token', 'acknowledge_exception'}, 'confirm')

    @app.get('/api/repricer-exception/requests/<request_id>')
    def repricer_exception_status(request_id):
        rejected = workflow_access(app, scope, 'repricer_exception_csrf')
        if rejected is not None: return rejected
        if controller is None: return jsonify(error='Price exceptions are unavailable.'), 503
        if request.args: return jsonify(error='Request status takes no parameters.'), 400
        try:
            result = controller.status(owner=workflow_owner(scope), request_id=request_id)
        except ValueError:
            return jsonify(error='Invalid request ID.'), 400
        if result is None: return jsonify(error='Request was not found.'), 404
        return jsonify(**result)
