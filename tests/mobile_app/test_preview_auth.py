import re

import pytest

from mobile_app import preview_auth
from mobile_app.server import create_app


# Synthetic test credential, never used by the running preview.
PASSWORD = "654321"
BASE = "https://phone-lab.trycloudflare.com"
LOCAL = {"REMOTE_ADDR": "127.0.0.1"}


@pytest.fixture
def client():
    app = create_app(trust_preview_proxy=True)
    app.config["TESTING"] = True
    preview_auth.protect_preview(app, PASSWORD)
    return app.test_client()


def get(client, path, **kwargs):
    return client.get(path, base_url=BASE, environ_overrides=LOCAL, **kwargs)


def login(client, password=PASSWORD, headers=None):
    page = get(client, "/preview-login")
    token = re.search(rb'name="csrf_token" value="([^"]+)"', page.data)[1].decode()
    return client.post("/preview-login", data={"password": password, "csrf_token": token}, base_url=BASE,
                       environ_overrides=LOCAL, headers={"Origin": BASE} if headers is None else headers)


@pytest.mark.parametrize("password", ["", "1234", "1234567", "abcdef", "１２３４５６", "123456\n"])
def test_password_must_be_six_ascii_digits(password):
    with pytest.raises(ValueError):
        preview_auth.validate_password(password)


@pytest.mark.parametrize("path", ["/", "/inventory", "/assets/inventory.mjs", "/assets/purchase-tax.mjs", "/print-test", "/print-test.pdf", "/sample-barcode.png", "/apple-touch-icon.png", "/assets/app.js", "/assets/scan-state.mjs", "/assets/manifest.webmanifest"])
def test_every_scanner_resource_requires_login(client, path):
    response = get(client, path)
    assert response.status_code == 302
    assert response.headers["Location"] == "/preview-login"
    assert PASSWORD.encode() not in response.data


@pytest.mark.parametrize("path", ["/api/decode", "/api/lookup", "/api/intake/review", "/api/intake/confirm"])
def test_unauthenticated_api_returns_structured_401_without_decoding(client, path):
    response = client.post(path, data=b"not decoded", base_url=BASE, environ_overrides=LOCAL)
    assert response.status_code == 401
    assert response.json["sign_in_required"] is True


def test_login_page_and_styles_available_without_password(client):
    response = get(client, "/preview-login")
    assert response.status_code == 200
    assert b'inputmode="numeric"' in response.data
    assert PASSWORD.encode() not in response.data
    assert get(client, "/assets/styles.css").status_code == 200
    assert "no-store" in response.headers["Cache-Control"]


def test_login_sets_secure_cookie_and_allows_repeat_decodes_after_five_seconds(client, monkeypatch):
    now = preview_auth.time.time()
    response = login(client)
    assert response.status_code == 303
    cookie = response.headers["Set-Cookie"]
    assert "__Host-phone-preview=" in cookie
    assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=Lax" in cookie
    assert "Path=/" in cookie and "Domain=" not in cookie
    assert PASSWORD not in cookie
    monkeypatch.setattr(preview_auth.time, "time", lambda: now + 60)
    png = get(client, "/sample-barcode.png").data
    for _ in range(3):
        response = client.post("/api/decode", data=png, content_type="image/png", base_url=BASE,
                               environ_overrides=LOCAL, headers={"Origin": BASE, "X-Scan-Request": "1"})
        assert response.status_code == 200
        assert response.json["codes"]


def test_login_expires_after_twelve_hours(client, monkeypatch):
    now = preview_auth.time.time()
    login(client)
    monkeypatch.setattr(preview_auth.time, "time", lambda: now + preview_auth.SESSION_SECONDS + 1)
    assert get(client, "/").status_code == 302


@pytest.mark.parametrize("headers", [{"Origin": "https://foreign.invalid"}, {"Origin": BASE, "Sec-Fetch-Site": "cross-site"}, {"Origin": "null", "Sec-Fetch-Site": "cross-site"}])
def test_login_rejects_cross_origin_even_with_valid_form_token(client, headers):
    assert login(client, headers=headers).status_code == 403
    assert get(client, "/").status_code == 302


@pytest.mark.parametrize("headers", [{}, {"Origin": "null"}])
def test_privacy_preserving_browser_form_can_login_with_token(client, headers):
    assert get(client, "/preview-login").headers["Referrer-Policy"] == "no-referrer"
    assert login(client, headers=headers).status_code == 303
    assert get(client, "/").status_code == 200


@pytest.mark.parametrize("token", [None, "wrong-token"])
@pytest.mark.parametrize("origin", [None, "null", BASE])
def test_login_requires_session_bound_form_token_for_every_origin(client, token, origin):
    get(client, "/preview-login")
    data = {"password": PASSWORD}
    if token is not None:
        data["csrf_token"] = token
    response = client.post("/preview-login", data=data, base_url=BASE,
                           environ_overrides=LOCAL, headers={"Origin": origin} if origin else {})
    assert response.status_code == 403
    assert get(client, "/").status_code == 302


def test_form_token_cannot_be_reused_by_another_browser(client):
    page = get(client, "/preview-login")
    token = re.search(rb'name="csrf_token" value="([^"]+)"', page.data)[1].decode()
    other_client = client.application.test_client()
    get(other_client, "/preview-login")
    response = other_client.post("/preview-login", data={"password": PASSWORD, "csrf_token": token},
                                 base_url=BASE, environ_overrides=LOCAL, headers={"Origin": "null"})
    assert response.status_code == 403


def test_wrong_password_does_not_authenticate(client):
    response = login(client, "000000")
    assert response.status_code == 401
    assert get(client, "/").status_code == 302


def test_rate_limit_survives_new_cookies_and_spoofed_ip_then_recovers(client, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(preview_auth.time, "monotonic", lambda: clock[0])
    for _ in range(preview_auth.MAX_ATTEMPTS):
        assert login(client, "000000").status_code == 401
    other_client = client.application.test_client()
    response = login(other_client, headers={"Origin": BASE, "X-Forwarded-For": "192.0.2.1"})
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "300"
    clock[0] += preview_auth.ATTEMPT_WINDOW
    assert login(other_client).status_code == 303


def test_restart_invalidates_old_session(client):
    login(client)
    cookie = client.get_cookie("__Host-phone-preview", domain="phone-lab.trycloudflare.com")
    new_app = create_app(trust_preview_proxy=True)
    preview_auth.protect_preview(new_app, PASSWORD)
    restarted = new_app.test_client()
    restarted.set_cookie("__Host-phone-preview", cookie.value, domain="phone-lab.trycloudflare.com")
    assert get(restarted, "/").status_code == 302


def test_password_login_never_accepts_http_or_non_loopback(client):
    response = client.post("/preview-login", data={"password": PASSWORD}, environ_overrides=LOCAL)
    assert response.status_code == 403
    response = client.get("/preview-login", base_url=BASE, environ_overrides={"REMOTE_ADDR": "192.0.2.1"})
    assert response.status_code == 403


def test_login_size_is_bounded(client):
    assert login(client, "x" * 1100).status_code == 413
