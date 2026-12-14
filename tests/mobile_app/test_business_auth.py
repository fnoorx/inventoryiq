import time
from urllib.parse import parse_qs, urlsplit

from authlib.jose import JsonWebKey, jwt
import pytest

from mobile_app.business_auth import protect_business, public_origin
from mobile_app.server import asset_version, create_app


ORIGIN = "https://inventory.example.test"
ISSUER = "https://cognito-idp.ca-central-1.amazonaws.com/ca-central-1_Test123"
CLIENT_ID = "testclient123"
EMAIL = "owner@example.test"


@pytest.fixture
def auth(monkeypatch):
    app = create_app(inventory_mode="business_readonly")
    remote = protect_business(app, origin=ORIGIN, issuer=ISSUER, client_id=CLIENT_ID,
                             allowed_emails=[EMAIL], session_key="test-key-" * 8)
    key = JsonWebKey.generate_key("RSA", 2048, is_private=True, options={"kid": "test-key"})
    metadata = {"issuer": ISSUER, "authorization_endpoint": "https://test.auth.ca-central-1.amazoncognito.com/oauth2/authorize",
                "token_endpoint": "https://test.auth.ca-central-1.amazoncognito.com/oauth2/token",
                "jwks_uri": ISSUER + "/.well-known/jwks.json", "id_token_signing_alg_values_supported": ["RS256"]}
    monkeypatch.setattr(remote, "load_server_metadata", lambda: metadata)
    remote.server_metadata.update(metadata)
    monkeypatch.setattr(remote, "fetch_jwk_set", lambda **kwargs: {"keys": [key.as_dict(is_private=False)]})
    client = app.test_client()
    params = parse_qs(urlsplit(client.get("/login", base_url=ORIGIN).location).query)
    claims = {"iss": ISSUER, "aud": CLIENT_ID, "sub": "approved-user", "iat": int(time.time()), "exp": int(time.time()) + 3600,
              "nonce": params["nonce"][0], "email": EMAIL, "email_verified": True, "token_use": "id"}
    exchanges = []
    def token(**kwargs):
        exchanges.append(kwargs)
        encoded = jwt.encode({"alg": "RS256", "kid": "test-key"}, claims, key).decode()
        return {"id_token": encoded, "token_type": "Bearer"}
    monkeypatch.setattr(remote, "fetch_access_token", token)
    return app, client, remote, claims, params, exchanges


def callback(auth, *, state=None):
    return auth[1].get("/auth/callback", query_string={"code": "synthetic-code", "state": state or auth[4]["state"][0]}, base_url=ORIGIN)


def test_real_signed_login_state_pkce_nonce_and_secure_cookie(auth):
    app, client, _, _, params, exchanges = auth
    assert params["code_challenge_method"] == ["S256"] and len(params["code_challenge"][0]) > 30
    assert params["redirect_uri"] == [ORIGIN + "/auth/callback"]
    result = callback(auth)
    assert result.status_code == 302 and result.location == "/stock"
    assert exchanges[0]["code_verifier"]
    cookie = result.headers["Set-Cookie"]
    for value in ["__Host-inventoryiq_session=", "Secure", "HttpOnly", "SameSite=Lax", "Path=/"]:
        assert value in cookie
    assert client.get("/stock", base_url=ORIGIN).status_code == 200
    assert client.get("/inventory", base_url=ORIGIN).location == "/stock"
    assert client.post("/api/intake/confirm", base_url=ORIGIN).status_code == 403
    with client.session_transaction(base_url=ORIGIN) as saved:
        assert set(saved) == {"_permanent", "business_user", "business_since", "business_until"}
        assert saved["business_until"] - saved["business_since"] == 30 * 24 * 60 * 60
    assert app.config["SESSION_REFRESH_EACH_REQUEST"] is False


@pytest.mark.parametrize("patch", [
    {"nonce": "wrong"}, {"nonce": "wrong", "nonce_supported": False}, {"iss": "https://evil.example"},
    {"aud": "other-client"}, {"exp": 1}, {"email": "stranger@example.test"}, {"email_verified": False},
    {"email_verified": "true"}, {"token_use": "access"}, {"sub": ""},
])
def test_invalid_signed_claims_never_authenticate(auth, patch):
    auth[3].update(patch)
    assert callback(auth).status_code == 403
    assert auth[1].get("/api/stock", base_url=ORIGIN).status_code == 401


def test_wrong_signature_never_authenticates(auth, monkeypatch):
    wrong = JsonWebKey.generate_key("RSA", 2048, is_private=True, options={"kid": "test-key"})
    monkeypatch.setattr(auth[2], "fetch_jwk_set", lambda **kwargs: {"keys": [wrong.as_dict(is_private=False)]})
    assert callback(auth).status_code == 403


def test_unverified_userinfo_without_id_token_is_rejected(auth, monkeypatch):
    monkeypatch.setattr(auth[2], "fetch_access_token", lambda **kwargs: {"userinfo": dict(auth[3])})
    assert callback(auth).status_code == 403


def test_wrong_state_and_replayed_callback_rejected(auth):
    assert callback(auth, state="foreign-state").status_code == 403
    assert not auth[5]
    assert callback(auth).status_code == 403


def test_expired_login_and_session(auth, monkeypatch):
    from mobile_app import business_auth
    now = time.time()
    monkeypatch.setattr(business_auth.time, "time", lambda: now + 601)
    assert callback(auth).status_code == 403


def test_session_expires_and_logout_rejects_foreign_origin(auth):
    callback(auth)
    client = auth[1]
    assert client.post("/logout", base_url=ORIGIN, headers={"Origin": "https://evil.example", "X-Scan-Request": "1"}).status_code == 403
    assert client.post("/logout", base_url=ORIGIN, headers={"Origin": ORIGIN, "X-Scan-Request": "1"}).status_code == 200
    assert client.get("/api/stock", base_url=ORIGIN).status_code == 401
    with client.session_transaction(base_url=ORIGIN) as saved:
        saved["business_user"] = "approved-user"
        saved["business_until"] = int(time.time()) - 1
    assert client.get("/api/stock", base_url=ORIGIN).status_code == 401


def test_gate_covers_assets_prints_scans_and_does_not_trust_proxy_headers(auth):
    client = auth[0].test_client()
    for path in ["/stock", "/assets/stock.mjs", f"/assets/{asset_version()}/stock.mjs",
                 "/print-test.pdf", "/sample-barcode.png"]:
        response = client.get(path, base_url=ORIGIN)
        assert response.location == "/login"
        assert response.headers["Cache-Control"] == "no-store"
    assert client.get("/healthz", base_url=ORIGIN).get_json() == {"status": "ok", "mode": "business_readonly"}
    result = client.get("/login", base_url="http://internal.example", headers={"X-Forwarded-Host": "evil.example", "X-Forwarded-Proto": "http"})
    assert parse_qs(urlsplit(result.location).query)["redirect_uri"] == [ORIGIN + "/auth/callback"]
    assert client.post("/api/decode", base_url=ORIGIN).status_code == 401


@pytest.mark.parametrize("origin", ["", "http://example.test", "https://example.test/", "https://user:password@example.test", "https://example.test/path", "https://example.test?x=1", "https://example.test:8080"])
def test_invalid_public_origins(origin):
    with pytest.raises(ValueError):
        public_origin(origin)


def test_session_renews_with_use_and_ends_after_a_year(auth, monkeypatch):
    from mobile_app import business_auth
    callback(auth)
    client, start = auth[1], time.time()
    with client.session_transaction(base_url=ORIGIN) as saved:
        first_until = saved["business_until"]
    # Used 20 days later: still signed in, and the 30 days restart from now.
    monkeypatch.setattr(business_auth.time, "time", lambda: start + 20 * 86400)
    response = client.get(f"/assets/{asset_version()}/stock.mjs", base_url=ORIGIN)
    assert response.status_code == 200
    assert "Set-Cookie" in response.headers
    assert response.headers["Cache-Control"] == "no-store"
    with client.session_transaction(base_url=ORIGIN) as saved:
        assert saved["business_until"] > first_until + 19 * 86400
    # Unused for more than 30 days: signed out.
    monkeypatch.setattr(business_auth.time, "time", lambda: start + 51 * 86400)
    assert client.get("/api/stock", base_url=ORIGIN).status_code == 401


def test_session_older_than_a_year_needs_sign_in_even_when_used(auth, monkeypatch):
    from mobile_app import business_auth
    callback(auth)
    client = auth[1]
    with client.session_transaction(base_url=ORIGIN) as saved:
        saved["business_since"] = int(time.time()) - 366 * 86400
    assert client.get("/stock", base_url=ORIGIN).location == "/login"
    with client.session_transaction(base_url=ORIGIN) as saved:
        assert "business_user" not in saved


def test_session_issued_before_long_sign_in_keeps_its_start(auth):
    callback(auth)
    client, old_until = auth[1], int(time.time()) + 3600
    with client.session_transaction(base_url=ORIGIN) as saved:
        del saved["business_since"]
        saved["business_until"] = old_until
    assert client.get("/api/stock", base_url=ORIGIN).status_code != 401
    with client.session_transaction(base_url=ORIGIN) as saved:
        assert saved["business_since"] == old_until - 12 * 3600  # its original sign-in time
