"""Device notification enrollment, preferences and preview tests."""

import time

from flask import jsonify, request, session

from mobile_app.push_subscriptions import PushConflict


def register_push_routes(app, *, push_config, push_store=None, local_push=None):
    def push_access(*, writing=False):
        if local_push is not None:
            if local_push.request_owner(writing=writing) is None:
                return jsonify(error="Open device notifications from this signed-in preview."), 403
            return None
        origin = app.extensions.get("business_auth_origin")
        if not origin:
            return jsonify(error="Device notifications require business sign-in."), 503
        if not session.get("business_user") or session.get("business_until", 0) <= time.time():
            return jsonify(error="Sign in to manage device notifications."), 401
        supplied_origin = request.headers.get("Origin")
        if (request.headers.get("X-Scan-Request") != "1"
                or request.headers.get("Sec-Fetch-Site") == "cross-site"
                or (writing and supplied_origin != origin)
                or (supplied_origin is not None and supplied_origin != origin)):
            return jsonify(error="Manage notifications from Settings."), 403

    def push_owner():
        return local_push.owner if local_push is not None else session["business_user"]

    @app.get("/api/push/config")
    def push_configuration():
        rejected = push_access()
        if rejected is not None:
            return rejected
        if not push_config.enabled:
            return jsonify(enabled=False)
        try:
            push_store.ready()
        except Exception:
            return jsonify(error="Device notifications are unavailable."), 503
        result = {"enabled": True, "public_key": push_config.public_key}
        if local_push is not None:
            result["test_enabled"] = True
        return jsonify(**result)

    @app.route("/api/push/subscriptions", methods=["POST", "DELETE"])
    def push_subscription():
        rejected = push_access(writing=True)
        if rejected is not None:
            return rejected
        if not push_config.enabled:
            return jsonify(error="Device notifications are disabled."), 503
        if request.content_length is None or request.content_length > 4096 or not request.is_json:
            return jsonify(error="Send one device subscription as JSON."), 400
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != ({"subscription"} if request.method == "POST" else {"endpoint"}):
            return jsonify(error="Send one device subscription."), 400
        try:
            if request.method == "POST":
                result = push_store.upsert(push_owner(), body["subscription"])
            else:
                result = push_store.revoke(push_owner(), body["endpoint"])
            return jsonify(**result)
        except PushConflict as exc:
            return jsonify(error=str(exc)), 409
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception:
            # Never include DB/provider exceptions: they can contain capabilities.
            return jsonify(error="Device notifications could not be saved. Retry from Settings."), 503

    @app.route("/api/push/preferences", methods=["POST", "PUT"])
    @app.route("/api/push/categories", methods=["POST", "PUT"])
    def push_preference():
        rejected = push_access(writing=True)
        if rejected is not None:
            return rejected
        if not push_config.enabled:
            return jsonify(error="Device notifications are disabled."), 503
        if request.content_length is None or request.content_length > 2300 or not request.is_json:
            return jsonify(error="Choose this device's alert preference."), 400
        body = request.get_json(silent=True)
        by_category = request.path == "/api/push/categories"
        expected = {"endpoint"}
        if request.method == "PUT":
            expected |= {"code", "enabled"} if by_category else {"routine_enabled"}
        if not isinstance(body, dict) or set(body) != expected:
            return jsonify(error="Choose this device's alert preference."), 400
        try:
            if by_category:
                change = (body["code"], body["enabled"]) if request.method == "PUT" else None
                result = push_store.categories(push_owner(), body["endpoint"], change=change)
            elif request.method == "POST":
                result = push_store.preference(push_owner(), body["endpoint"])
            else:
                result = push_store.set_routine(push_owner(), body["endpoint"],
                                                body["routine_enabled"])
            return jsonify(**result)
        except PushConflict as exc:
            return jsonify(error=str(exc)), 409
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception:
            return jsonify(error="Device alert preferences are unavailable. Retry from Settings."), 503

    @app.post("/api/push/test")
    def local_push_test():
        if local_push is None:
            return jsonify(error="Not found."), 404
        rejected = push_access(writing=True)
        if rejected is not None:
            return rejected
        if (request.args or request.content_length is None or request.content_length > 4096
                or not request.is_json):
            return jsonify(error="Choose one local device alert test."), 400
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or set(body) != {"endpoint", "request_id", "routine"}:
            return jsonify(error="Choose one local device alert test."), 400
        try:
            return jsonify(**local_push.test_alert(**body))
        except PushConflict as exc:
            return jsonify(error=str(exc)), 409
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception:
            return jsonify(error="Local device alert outcome needs review in Activity."), 503
