"""Cognito login for the prepared read-only business app (never the preview PIN)."""
from datetime import timedelta
import re
import secrets
import time
from urllib.parse import urlsplit

from authlib.integrations.flask_client import OAuth
from flask import jsonify, redirect, request, session


# Stay signed in while the app is used at least once every 30 days; sign in
# again at least once a year. Rotating the session secret signs out every device.
SESSION_SECONDS = 30 * 24 * 60 * 60
MAX_SESSION_SECONDS = 365 * 24 * 60 * 60
RENEW_AFTER_SECONDS = 60 * 60  # rewrite the cookie at most hourly


def public_origin(value):
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.path or parsed.query or parsed.fragment or parsed.port not in {None, 443}):
        raise ValueError("PHONE_PUBLIC_ORIGIN must be an HTTPS origin without a path.")
    return f"https://{parsed.netloc}"


class CanonicalOrigin:
    """Use configured public origin, never visitor-supplied forwarded headers.

    The production listener must accept traffic only from its private gateway.
    This is not an authentication mechanism or a replacement for that firewall.
    """
    def __init__(self, app, origin):
        self.app, self.origin = app, urlsplit(public_origin(origin))

    def __call__(self, environ, start_response):
        environ["wsgi.url_scheme"] = "https"
        environ["HTTP_HOST"] = self.origin.netloc
        environ["SERVER_NAME"] = self.origin.hostname
        environ["SERVER_PORT"] = "443"
        return self.app(environ, start_response)


def protect_business(app, *, origin, issuer, client_id, allowed_emails, session_key):
    origin = public_origin(origin)
    if not re.fullmatch(r"https://cognito-idp\.[a-z0-9-]+\.amazonaws\.com/[a-z0-9-]+_[A-Za-z0-9]+", issuer):
        raise ValueError("Configure the exact Cognito user-pool issuer.")
    if not re.fullmatch(r"[A-Za-z0-9]{1,128}", client_id):
        raise ValueError("Configure the Cognito public app client ID.")
    emails = {email.strip().lower() for email in allowed_emails if isinstance(email, str) and "@" in email}
    if not emails or not isinstance(session_key, str) or len(session_key) < 64:
        raise ValueError("Business login requires allowed emails and a random session key of at least 64 characters.")
    app.config.update(SECRET_KEY=session_key, SESSION_COOKIE_NAME="__Host-inventoryiq_session",
                      SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_PATH="/",
                      PERMANENT_SESSION_LIFETIME=timedelta(seconds=SESSION_SECONDS),
                      SESSION_REFRESH_EACH_REQUEST=False)
    app.wsgi_app = CanonicalOrigin(app.wsgi_app, origin)
    app.extensions["business_auth_origin"] = origin
    oauth = OAuth(app)
    client = oauth.register("business", client_id=client_id,
        server_metadata_url=f"{issuer}/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email", "code_challenge_method": "S256",
                       "token_endpoint_auth_method": "none", "timeout": 10},
        claims_options={"iss": {"essential": True, "value": issuer},
                        "aud": {"essential": True, "value": client_id}})

    @app.get("/healthz")
    def business_health():
        return jsonify(status="ok", mode="business_readonly")

    @app.get("/login")
    def business_login():
        session.clear()
        session["business_nonce"] = secrets.token_urlsafe(32)
        session["login_started"] = int(time.time())
        try:
            return client.authorize_redirect(f"{origin}/auth/callback", nonce=session["business_nonce"])
        except Exception as exc:
            app.logger.warning("Business login unavailable (%s)", type(exc).__name__)
            session.clear()
            return "Sign-in is unavailable. Retry the inventory link shortly.", 503

    @app.get("/auth/callback")
    def business_callback():
        nonce, started = session.get("business_nonce"), session.get("login_started", 0)
        try:
            if not nonce or not 0 <= time.time() - started <= 600:
                raise ValueError("Login expired")
            # Authlib validates OAuth state, PKCE, signature, issuer, audience
            # and expiry. Independently require the nonce even with older
            # Authlib releases that recognize nonce_supported=false.
            token = client.authorize_access_token(claims_options={
                "iss": {"essential": True, "value": issuer},
                "aud": {"essential": True, "value": client_id},
            }, leeway=30)
            if not isinstance(token.get("id_token"), str) or not token["id_token"]:
                raise ValueError("Missing verified ID token")
            claims = token.get("userinfo", {})
            if (claims.get("nonce") != nonce or claims.get("token_use") != "id"
                    or claims.get("iss") != issuer or claims.get("aud") != client_id
                    or claims.get("email_verified") is not True
                    or str(claims.get("email", "")).lower() not in emails or not claims.get("sub")):
                raise ValueError("Account not allowed")
        except Exception as exc:
            app.logger.warning("Business sign-in rejected (%s)", type(exc).__name__)
            session.clear()
            return "Sign-in could not be verified. Open /login to try again with your approved account.", 403
        # Never put access/refresh/ID tokens or provider responses in cookies.
        session.clear()
        session.permanent = True
        now = int(time.time())
        session["business_user"] = claims["sub"]
        session["business_since"] = now
        session["business_until"] = now + SESSION_SECONDS
        return redirect("/stock")

    @app.before_request
    def require_business_login():
        if request.endpoint in {"business_health", "business_login", "business_callback", "business_signed_out"}:
            return None
        if not session.get("business_user") or session.get("business_until", 0) <= time.time():
            if request.path.startswith("/api/"):
                return jsonify(error="Sign-in expired. Open /login to sign in again."), 401
            return redirect("/login")
        now = int(time.time())
        since = session.get("business_since")
        if since is None and type(session.get("business_until")) in (int, float):
            # Issued before long sessions: those lasted 12 hours from sign-in.
            since = session["business_since"] = min(int(session["business_until"]) - 12 * 60 * 60, now)
        if type(since) is not int or not 0 <= now - since < MAX_SESSION_SECONDS:
            session.clear()
            if request.path.startswith("/api/"):
                return jsonify(error="Sign-in expired. Open /login to sign in again."), 401
            return redirect("/login")
        # Sliding renewal: each use extends the 30 days, capped at the yearly limit.
        renewed = min(now + SESSION_SECONDS, since + MAX_SESSION_SECONDS)
        if renewed - session["business_until"] >= RENEW_AFTER_SECONDS:
            session["business_until"] = renewed
        # The scanner and purchase pages, and their intake API, exist only when
        # the reviewed handoff injected the business purchase controller.
        intake = app.extensions.get("business_purchase_intake") is True
        if (request.path == "/" or request.path == "/inventory") and not intake:
            return redirect("/stock")
        if request.path.startswith("/api/intake/") and not intake:
            return jsonify(error="Business purchases are disabled until live intake is separately approved."), 403

    @app.post("/logout")
    def business_logout():
        if (request.headers.get("Origin") != origin or request.headers.get("X-Scan-Request") != "1"
                or request.headers.get("Sec-Fetch-Site") == "cross-site"):
            return jsonify(error="Sign out from Settings."), 403
        session.clear()
        return jsonify(signed_out=True)

    @app.get("/signed-out")
    def business_signed_out():
        return "<p>Signed out of the inventory app.</p><p><a href='/login'>Sign in again</a></p>"

    return client
