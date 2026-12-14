"""Session and origin checks shared by isolated and copied-data workflows."""
import hmac
import secrets
import time

from flask import jsonify, request, session


def workflow_access(app, scope, csrf_key, writing=False):
    if scope in ("business_rehearsal", "business"):
        if not session.get("business_user") or session.get("business_until", 0) <= time.time():
            return jsonify(error="Sign in again."), 401
        origin = app.extensions.get("business_auth_origin")
        if not origin:
            return jsonify(error="App origin is unavailable."), 403
    else:
        authenticated = session.get("authenticated_at")
        if not isinstance(authenticated, (int, float)) or not 0 <= time.time() - authenticated < 43200:
            return jsonify(error="Sign in to the isolated preview."), 401
        origin = request.host_url.rstrip("/")
    supplied = request.headers.get("Origin")
    if (not request.is_secure or request.headers.get("X-Scan-Request") != "1"
            or request.headers.get("Sec-Fetch-Site") == "cross-site"
            or (writing and supplied != origin) or (supplied is not None and supplied != origin)):
        return jsonify(error="Open this workflow from the app."), 403
    if writing:
        expected, provided = session.get(csrf_key), request.headers.get("X-CSRF-Token", "")
        if not isinstance(expected, str) or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("ascii")):
            return jsonify(error="Reload this workflow before saving."), 403


def workflow_owner(scope):
    return str(session["business_user"]) if scope in ("business_rehearsal", "business") else "preview-owner"


def workflow_config(app, scope, csrf_key, *, enabled, **details):
    rejected = workflow_access(app, scope, csrf_key)
    if rejected is not None:
        return rejected
    if request.args:
        return jsonify(error="Configuration takes no parameters."), 400
    if not enabled:
        return jsonify(enabled=False)
    if csrf_key not in session:
        session[csrf_key] = secrets.token_urlsafe(32)
    return jsonify(enabled=True, scope=scope, csrf_token=session[csrf_key], **details)


def workflow_body(scope, keys, maximum, *, optional=(), alternate=None):
    if (request.content_length is None or request.content_length > maximum
            or not request.is_json or request.args):
        return None
    value = request.get_json(silent=True)
    if not isinstance(value, dict) or value.get("scope") != scope:
        return None
    actual = value.keys()
    if (keys <= actual <= keys.union(optional)) or actual == alternate:
        return value
    return None


def workflow_json(scope, /, **result):
    if result.get("scope") == "isolated_test":
        result["scope"] = scope
    return jsonify(**result)
