"""Guards every test from live systems.

Several modules load the real .env on import (live StockX tokens, the Sheet ID,
a database path). Each test runs with those settings removed, no outbound
network, and no way to rewrite .env or open the live Google Sheet.
"""

import socket

import pytest

from services import credentials
from utils import sheets_api, stockx_api

LIVE_SETTINGS = (
    "DATABASE_URL",
    "INVENTORY_DATABASE_PATH",
    "STOCKX_ACCESS_TOKEN",
    "STOCKX_REFRESH_TOKEN",
    "STOCKX_CLIENT_ID",
    "STOCKX_CLIENT_SECRET",
    "STOCKX_API_KEY",
    "SHEET_ID",
    "OPENAI_API_KEY",
    "APPLICATION_SECRET_ARN",
    "DATABASE_SECRET_ARN",
    "STOCKX_TOKEN_SECRET_ARN",
    "DATABASE_HOST",
    "DATABASE_NAME",
    "PERFORMANCE_METRICS_ENABLED",
    "BOT_ROLE",
    "STOCKX_SYNC_POLL_ENABLED",
    "PHONE_APP_ENABLED",
    "PHONE_PUBLIC_ORIGIN",
    "PHONE_COGNITO_ISSUER",
    "PHONE_COGNITO_CLIENT_ID",
    "PHONE_ALLOWED_EMAILS",
    "PHONE_SESSION_SECRET_ARN",
)
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


@pytest.fixture(autouse=True)
def isolate_from_live_systems(monkeypatch, tmp_path):
    for name in LIVE_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CREDENTIALS_BACKEND", "local")
    # Code that builds a repository without a path lands in a throwaway database.
    monkeypatch.setenv("INVENTORY_DATABASE_PATH", str(tmp_path / "default-inventory.db"))

    def refuse_sheet(*args, **kwargs):
        raise RuntimeError("tests must not open the live Google Sheet; pass a fake sheet")

    monkeypatch.setattr(sheets_api, "get_client", refuse_sheet)

    # Token helpers default to the real .env; point them at a throwaway copy.
    fake_env = tmp_path / "test.env"
    fake_env.write_text("")
    monkeypatch.setattr(stockx_api, "ENV_PATH", str(fake_env))
    real_set_key = credentials.set_key

    def set_key_outside_real_env(path, *args, **kwargs):
        if str(path) == str(credentials.ENV_PATH):
            raise RuntimeError("tests must not rewrite the real .env")
        return real_set_key(path, *args, **kwargs)

    monkeypatch.setattr(credentials, "set_key", set_key_outside_real_env)
    for key in ("access_token", "refresh_token", "expires_at"):
        monkeypatch.setitem(stockx_api.token_store, key, None)

    real_connect = socket.socket.connect

    def local_connect(sock, address):
        host = address[0] if isinstance(address, tuple) else address
        if host not in LOCAL_HOSTS:
            raise RuntimeError(f"tests must not open network connections (tried {address!r})")
        return real_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", local_connect)
