"""Authenticated default-off local listing-link rehearsal routes."""
import hmac
import secrets
import time

from flask import jsonify, request, session

from mobile_app.listing_links import IsolatedListingLinks


def register_listing_links(app, *, controller=None, inventory_mode="local_test"):
    if controller is not None and (inventory_mode != "local_test"
                                  or type(controller) is not IsolatedListingLinks):
        raise ValueError("Listing links require an explicit isolated test controller.")

    def access(writing=False):
        signed = session.get("authenticated_at")
        if type(signed) not in {int, float} or not 0 <= time.time() - signed < 43200:
            return jsonify(error="Sign in to the isolated preview."), 401
        origin = request.host_url.rstrip("/")
        if (not request.is_secure or request.headers.get("X-Scan-Request") != "1"
                or request.headers.get("Sec-Fetch-Site") == "cross-site"
                or request.headers.get("Origin") not in ({origin} if writing else {None, origin})):
            return jsonify(error="Open test listing links from this app."), 403
        if writing:
            expected = session.get("listing_links_csrf")
            if not isinstance(expected, str) or not hmac.compare_digest(
                    request.headers.get("X-CSRF-Token", "").encode(), expected.encode()):
                return jsonify(error="Reload Operations before confirming a test link."), 403

    @app.get("/api/operations/listing-links/config")
    def listing_links_config():
        rejected = access()
        if rejected is not None:
            return rejected
        if request.args:
            return jsonify(error="Configuration takes no parameters."), 400
        if controller is None or not controller.listings:
            return jsonify(enabled=False)
        session.setdefault("listing_links_csrf", secrets.token_urlsafe(32))
        return jsonify(enabled=True, scope="isolated_test", csrf_token=session["listing_links_csrf"])

    def operation(confirm=False):
        rejected = access(writing=True)
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Test listing links are disabled."), 503
        if request.args or not request.is_json or request.content_length is None or request.content_length > 3000:
            return jsonify(error="Review one test listing and inventory ID."), 400
        body = request.get_json(silent=True)
        keys = {"scope", "inventory_id", "listing_id"}
        if confirm:
            keys |= {"request_id", "review_token"}
        if not isinstance(body, dict) or set(body) != keys or body.get("scope") != "isolated_test":
            return jsonify(error="Review one test listing and inventory ID."), 400
        try:
            args = {key: value for key, value in body.items() if key != "scope"}
            result = (controller.confirm if confirm else controller.review)(owner="preview-owner", **args)
            return jsonify(**result)
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            return jsonify(error="Test link outcome unavailable. Check its saved request and Activity."), 503

    @app.post("/api/operations/listing-links/review")
    def listing_links_review():
        return operation()

    @app.post("/api/operations/listing-links/confirm")
    def listing_links_confirm():
        return operation(confirm=True)

    @app.get("/api/operations/listing-links/requests/<request_id>")
    def listing_links_status(request_id):
        rejected = access()
        if rejected is not None:
            return rejected
        if controller is None:
            return jsonify(error="Test listing links are disabled."), 503
        if request.args:
            return jsonify(error="Status takes no parameters."), 400
        try:
            value = controller.status(owner="preview-owner", request_id=request_id)
        except ValueError:
            value = None
        return jsonify(**value) if value else (jsonify(error="Test link request not found."), 404)
