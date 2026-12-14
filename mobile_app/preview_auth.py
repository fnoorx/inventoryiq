"""Password gate for the temporary, single-user phone preview only."""

from collections import deque
from datetime import timedelta
import hmac
import re
import secrets
import threading
import time

from flask import jsonify, redirect, render_template, request, session


SESSION_SECONDS = 12 * 60 * 60
ATTEMPT_WINDOW = 5 * 60
MAX_ATTEMPTS = 5


def validate_password(password: str) -> str:
    if not re.fullmatch(r"[0-9]{6}", password):
        raise ValueError("The preview password must be exactly six digits.")
    return password


def protect_preview(app, password: str) -> None:
    password = validate_password(password)
    app.config.update(
        SECRET_KEY=secrets.token_bytes(32),
        SESSION_COOKIE_NAME="__Host-phone-preview",
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(seconds=SESSION_SECONDS),
        SESSION_REFRESH_EACH_REQUEST=False,
    )
    attempts = deque()
    lock = threading.Lock()

    @app.before_request
    def require_preview_password():
        # Only the launcher enables this gate, behind the loopback HTTPS proxy.
        if not request.is_secure:
            return jsonify(error="Open the HTTPS preview link."), 403
        if request.path == "/preview-login" or (
            request.path == "/assets/styles.css" and request.method == "GET"
        ):
            return None
        authenticated_at = session.get("authenticated_at")
        if isinstance(authenticated_at, (float, int)) and 0 <= time.time() - authenticated_at < SESSION_SECONDS:
            return None
        if request.path.startswith("/api/") or request.method not in {"GET", "HEAD"}:
            return jsonify(error="Your preview session ended. Reload and enter the preview password.", sign_in_required=True), 401
        return redirect("/preview-login")

    @app.route("/preview-login", methods=["GET", "POST"])
    def preview_login():
        error = None
        status = 200
        if request.method == "POST":
            # no-referrer can turn a browser form's Origin into "null".
            # A session-bound form token proves it came from our login page;
            # still reject explicit foreign origins and cross-site requests.
            origin = request.headers.get("Origin")
            if origin not in {None, "null", f"https://{request.host}"} or request.headers.get("Sec-Fetch-Site") == "cross-site":
                return jsonify(error="Open the preview login on this server."), 403
            if request.content_length is None or request.content_length > 1024:
                return jsonify(error="Login form is too large."), 413
            expected_token = session.get("login_csrf")
            submitted_token = request.form.get("csrf_token", "")
            if not isinstance(expected_token, str) or not hmac.compare_digest(submitted_token.encode("utf-8"), expected_token.encode("ascii")):
                return jsonify(error="This login page expired. Open the scanner link again and retry."), 403
            now = time.monotonic()
            with lock:
                while attempts and now - attempts[0] >= ATTEMPT_WINDOW:
                    attempts.popleft()
                # A global limit is deliberate: spoofing forwarded client IPs,
                # clearing cookies, or switching addresses cannot reset it.
                if len(attempts) >= MAX_ATTEMPTS:
                    response = app.make_response((render_template("preview-login.html", csrf_token=expected_token, error="Too many tries. Wait five minutes, then retry."), 429))
                    response.headers["Retry-After"] = str(ATTEMPT_WINDOW)
                    return response
                attempts.append(now)
            candidate = request.form.get("password", "")
            if hmac.compare_digest(candidate.encode("utf-8"), password.encode("ascii")):
                session.clear()
                session.permanent = True
                session["authenticated_at"] = time.time()
                return redirect("/", code=303)
            error = "That password did not match. Try again."
            status = 401
        if "login_csrf" not in session:
            session["login_csrf"] = secrets.token_urlsafe(32)
        return render_template("preview-login.html", csrf_token=session["login_csrf"], error=error), status
