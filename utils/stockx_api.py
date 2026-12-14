from datetime import UTC, datetime, timedelta
import os
import sys
import threading
import time
from urllib.parse import urlencode

from dotenv import load_dotenv
from flask import Flask, jsonify, redirect, request
import requests
from werkzeug.serving import make_server

ROOT_DIR = os.path.dirname(os.path.dirname(__file__))
if __package__ in {None, ""}:
    sys.path.insert(0, ROOT_DIR)

from services.credentials import credentials_backend, load_stockx_tokens, save_stockx_tokens

ENV_PATH = os.path.join(ROOT_DIR, ".env")
if credentials_backend() == "local":
    load_dotenv(ENV_PATH)

DOMAIN = "accounts.stockx.com"
ACCESS_TOKEN_URL = f"https://{DOMAIN}/oauth/token"

PORT = 8000
CALLBACK_URL = REDIRECT_URI = os.getenv("NGROK_URL")

AUDIENCE = "gateway.stockx.com"
GRANT_TYPE = "authorization_code"

app = Flask(__name__)

token_store = {
    "access_token": os.getenv("STOCKX_ACCESS_TOKEN"),
    "refresh_token": os.getenv("STOCKX_REFRESH_TOKEN"),
    "expires_at": None,
}
_token_refresh_lock = threading.RLock()
TOKEN_REQUEST_TIMEOUT_SECONDS = 20
DEFAULT_TOKEN_EXPIRES_IN_SECONDS = 12 * 60 * 60


def store_tokens(data):
    """Persist refreshed tokens before publishing them to the running process."""
    access_token = data["access_token"]
    refresh_token = data.get("refresh_token", token_store["refresh_token"])
    expires_in = data.get("expires_in", DEFAULT_TOKEN_EXPIRES_IN_SECONDS)
    expires_at = datetime.now(UTC) + timedelta(seconds=expires_in - 300)

    save_stockx_tokens(access_token, refresh_token, ENV_PATH)
    token_store.update(access_token=access_token, refresh_token=refresh_token, expires_at=expires_at)
    print(f"[token] stored - expires at {token_store['expires_at'].isoformat()}")


def refresh_access_token():
    with _token_refresh_lock:
        if not token_store["refresh_token"]:
            print("[token] no refresh token available - login required")
            return False

        resp = requests.post(
            ACCESS_TOKEN_URL,
            json={
                "grant_type": "refresh_token",
                "client_id": os.getenv("STOCKX_CLIENT_ID"),
                "client_secret": os.getenv("STOCKX_CLIENT_SECRET"),
                "refresh_token": token_store["refresh_token"],
            },
            timeout=TOKEN_REQUEST_TIMEOUT_SECONDS,
        )

        if resp.status_code == 200:
            store_tokens(resp.json())
            print("[token] refreshed successfully")
            return True

        print(f"[token] refresh failed ({resp.status_code})")
        token_store["access_token"] = None
        token_store["expires_at"] = None
        return False


def get_access_token():
    return token_store["access_token"]


def token_needs_refresh(now: datetime | None = None) -> bool:
    if not token_store["access_token"]:
        return True
    expires_at = token_store["expires_at"]
    return bool(expires_at and (now or datetime.now(UTC)) >= expires_at)


def get_valid_access_token(rejected_token: str | None = None):
    """Return a usable token, refreshing once per expiry or rejected token."""

    current_token = token_store["access_token"]
    if rejected_token is None and current_token and not token_needs_refresh():
        return current_token

    with _token_refresh_lock:
        current_token = token_store["access_token"]
        if rejected_token is not None:
            # Another request may already have replaced the rejected token.
            if current_token and current_token != rejected_token:
                return current_token
        elif current_token and not token_needs_refresh():
            return current_token

        if refresh_access_token():
            return token_store["access_token"]
        return None


def ensure_valid_token():
    """
    Ensure the process has a usable StockX access token.

    Normal bot startup should call this directly. The Flask app is only needed
    for the one-time browser OAuth callback flow.
    """
    with _token_refresh_lock:
        # expires_at is only set after this process refreshes, so startup still refreshes once.
        if token_store["expires_at"] and not token_needs_refresh():
            return token_store["access_token"]

        token_store.update(load_stockx_tokens(ENV_PATH))
        token_store["expires_at"] = None
        saved_token = token_store["access_token"]

        if token_store["refresh_token"]:
            print("[startup] found existing refresh token - attempting refresh")
            try:
                if refresh_access_token():
                    return token_store["access_token"]
            except requests.RequestException as exc:
                print(f"[startup] refresh failed ({type(exc).__name__})")
            # The saved token may still be valid; StockX rejects it (401) if not,
            # and that rejection triggers another refresh.
            token_store["access_token"] = saved_token
            token_store["expires_at"] = None

        return token_store["access_token"]


def run_timed_server(timeout_seconds=30):
    """Run the Flask helper briefly for manual OAuth, then stop."""
    server = make_server("0.0.0.0", PORT, app)
    server.timeout = 1
    deadline = time.monotonic() + timeout_seconds

    print(f"[startup] Flask helper listening on port {PORT} for {timeout_seconds} seconds")
    try:
        while time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()
        print("[startup] Flask helper stopped")


@app.route("/login")
def login():
    client_id = os.getenv("STOCKX_CLIENT_ID")
    if not client_id or not CALLBACK_URL:
        return (
            jsonify(
                {
                    "error": "Missing STOCKX_CLIENT_ID or NGROK_URL in root .env",
                    "env_path": ENV_PATH,
                    "client_id_loaded": bool(client_id),
                    "callback_loaded": bool(CALLBACK_URL),
                }
            ),
            500,
        )

    auth_url = f"https://{DOMAIN}/authorize?{urlencode({
        'response_type': 'code',
        'client_id': client_id,
        'redirect_uri': CALLBACK_URL,
        'scope': 'offline_access openid',
        'audience': AUDIENCE,
    })}"
    return redirect(auth_url)


@app.route("/callback")
def callback():
    code = request.args.get("code")
    if not code:
        return "Authorization code not found", 400

    resp = requests.post(
        ACCESS_TOKEN_URL,
        json={
            "grant_type": GRANT_TYPE,
            "client_id": os.getenv("STOCKX_CLIENT_ID"),
            "client_secret": os.getenv("STOCKX_CLIENT_SECRET"),
            "code": code,
            "redirect_uri": CALLBACK_URL,
        },
        timeout=TOKEN_REQUEST_TIMEOUT_SECONDS,
    )

    if resp.status_code != 200:
        return jsonify({"error": "StockX authorization failed."}), resp.status_code

    store_tokens(resp.json())
    return jsonify(
        {
            "message": "Authenticated - tokens will auto-refresh.",
            "expires_at": token_store["expires_at"].isoformat(),
        }
    )


@app.route("/token")
def token():
    access = get_access_token()
    if not access:
        return jsonify({"error": "No valid token. Visit /login first."}), 401
    return jsonify(
        {
            "access_token": access,
            "expires_at": token_store["expires_at"].isoformat() if token_store["expires_at"] else None,
        }
    )


if __name__ == "__main__":
    if not os.getenv("STOCKX_CLIENT_ID") or not os.getenv("STOCKX_CLIENT_SECRET") or not CALLBACK_URL:
        raise RuntimeError(
            f"Missing STOCKX_CLIENT_ID, STOCKX_CLIENT_SECRET, or NGROK_URL in {ENV_PATH}"
        )

    ensure_valid_token()
    run_timed_server(timeout_seconds=30)
