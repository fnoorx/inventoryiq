from types import SimpleNamespace

import pytest
import requests
from waitress import create_server

from mobile_app.business import BusinessServer, business_headers, start_business_app


def test_disabled_by_default_and_not_an_implicit_writer(monkeypatch):
    monkeypatch.delenv("PHONE_APP_ENABLED", raising=False)
    assert start_business_app() is None
    monkeypatch.setenv("PHONE_APP_ENABLED", "yes")
    with pytest.raises(ValueError, match="0 or 1"):
        start_business_app()
    monkeypatch.setenv("PHONE_APP_ENABLED", "1")
    with pytest.raises(ValueError, match="standalone runtime and AWS"):
        start_business_app()


def settings(monkeypatch):
    monkeypatch.setenv("PHONE_APP_ENABLED", "1")
    monkeypatch.setenv("INVENTORYIQ_RUNTIME", "standalone")
    monkeypatch.setenv("CREDENTIALS_BACKEND", "aws")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://internal.example/inventory")
    monkeypatch.setenv("PHONE_PUBLIC_ORIGIN", "https://inventory.example.test")
    monkeypatch.setenv("PHONE_COGNITO_ISSUER", "https://cognito-idp.ca-central-1.amazonaws.com/ca-central-1_Test123")
    monkeypatch.setenv("PHONE_COGNITO_CLIENT_ID", "testclient123")
    monkeypatch.setenv("PHONE_ALLOWED_EMAILS", '["owner@example.test"]')
    monkeypatch.setenv("PHONE_SESSION_SECRET_ARN", "synthetic-secret-id")


def test_prepared_runtime_no_writer_migrations_or_secret_logs(monkeypatch):
    from services import credentials, database
    import boto3
    import waitress
    settings(monkeypatch)
    monkeypatch.setenv("DEPLOYMENT_BUCKET", "synthetic-bucket")
    monkeypatch.delenv("PHONE_FEED_ENABLED", raising=False)
    monkeypatch.setattr(boto3, "client", lambda *args, **kwargs: pytest.fail("FEED S3 read must stay off"))
    calls = []
    engine = SimpleNamespace(dispose=lambda: calls.append("disposed"))
    monkeypatch.setattr(database, "create_engine_for_url", lambda url: engine)
    monkeypatch.setattr(credentials, "_read_secret", lambda secret: {"session_key": "synthetic-key-" * 8})
    def fake_server(app, **kwargs):
        calls.append(kwargs)
        assert app.test_client().get("/healthz").get_json()["mode"] == "business_readonly"
        assert app.test_client().get("/api/stock").status_code == 401
        assert app.test_client().post("/api/intake/confirm").status_code == 401
        return SimpleNamespace(run=lambda: None, close=lambda: calls.append("closed"),
                               asyncore=SimpleNamespace(close_all=lambda **kwargs: None), _map={},
                               task_dispatcher=SimpleNamespace(shutdown=lambda: calls.append("shutdown")))
    monkeypatch.setattr(waitress, "create_server", fake_server)
    server = start_business_app()
    assert calls[0]["port"] == 8080
    assert server.source_scans.feed()["status"] == "unavailable"
    server.close()
    assert calls[-3:] == ["shutdown", "closed", "disposed"]


def test_invalid_auth_configuration_disposes_engine_before_listener(monkeypatch):
    from services import credentials, database
    import waitress
    settings(monkeypatch)
    calls = []
    monkeypatch.setenv("PHONE_PUBLIC_ORIGIN", "http://insecure.example")
    monkeypatch.setattr(credentials, "_read_secret", lambda secret: {"session_key": "synthetic-key-" * 8})
    monkeypatch.setattr(database, "create_engine_for_url", lambda url: SimpleNamespace(dispose=lambda: calls.append("disposed")))
    monkeypatch.setattr(waitress, "create_server", lambda *args, **kwargs: pytest.fail("Must not open a listener"))
    with pytest.raises(ValueError, match="HTTPS"):
        start_business_app()
    assert calls == ["disposed"]


def test_waitress_thread_serves_and_stops_locally():
    from mobile_app.server import create_app
    from mobile_app.business_auth import protect_business
    app = create_app(inventory_mode="business_readonly")
    protect_business(app, origin="https://inventory.example.test",
        issuer="https://cognito-idp.ca-central-1.amazonaws.com/ca-central-1_Test123", client_id="testclient123",
        allowed_emails=["owner@example.test"], session_key="synthetic-key-" * 8)
    server = create_server(app, host="127.0.0.1", port=0, threads=1)
    disposed = []
    runtime = BusinessServer(server, SimpleNamespace(dispose=lambda: disposed.append(True)))
    try:
        reply = requests.get(f"http://127.0.0.1:{server.effective_port}/healthz", timeout=3)
        assert reply.status_code == 200
        assert requests.get(f"http://127.0.0.1:{server.effective_port}/api/stock", timeout=3).status_code == 401
    finally:
        runtime.close()
    assert not runtime.thread.is_alive()
    assert disposed == [True]


def test_business_server_keeps_engine_when_source_drain_times_out():
    calls = []
    server = SimpleNamespace(
        run=lambda: None, close=lambda: calls.append("listener closed"),
        asyncore=SimpleNamespace(close_all=lambda **kwargs: None), _map={},
        task_dispatcher=SimpleNamespace(shutdown=lambda: calls.append("requests stopped")),
    )
    drain_calls = []
    def drain():
        drain_calls.append(True)
        if len(drain_calls) == 1:
            raise RuntimeError("source still running")
    source = SimpleNamespace(close=drain)
    runtime = BusinessServer(server, SimpleNamespace(dispose=lambda: calls.append("engine disposed")),
                             source_scans=source)
    with pytest.raises(RuntimeError, match="source still running"):
        runtime.close()
    assert calls == ["requests stopped", "listener closed"]
    runtime.close()
    runtime.close()
    assert len(drain_calls) == 2
    assert calls == ["requests stopped", "listener closed", "engine disposed"]


def test_business_catalog_headers_use_existing_secret_without_environment_export(monkeypatch):
    from unittest.mock import Mock
    monkeypatch.setenv("STOCKX_API_KEY", "synthetic-api-key")
    monkeypatch.setenv("STOCKX_TOKEN_SECRET_ARN", "existing-token-secret")
    monkeypatch.setenv("STOCKX_ACCESS_TOKEN", "stale-environment-token")
    token_reader = Mock(return_value={"access_token": "current-in-memory-token", "refresh_token": "never-used"})
    assert business_headers(token_reader=token_reader) == {
        "x-api-key": "synthetic-api-key", "Authorization": "Bearer current-in-memory-token"}
    token_reader.assert_called_once_with("existing-token-secret")
    import os
    assert os.environ["STOCKX_ACCESS_TOKEN"] == "stale-environment-token"


def test_phone_catalog_secret_read_is_bounded_and_does_not_export_tokens(monkeypatch):
    from unittest.mock import Mock
    import boto3
    import os

    monkeypatch.setenv("STOCKX_API_KEY", "synthetic-api-key")
    monkeypatch.setenv("STOCKX_TOKEN_SECRET_ARN", "existing-token-secret")
    monkeypatch.setenv("STOCKX_ACCESS_TOKEN", "stale-environment-token")
    client = Mock()
    client.get_secret_value.return_value = {"SecretString": '{"access_token":"read-only-test-token","refresh_token":"private"}'}
    create = Mock(return_value=client)
    monkeypatch.setattr(boto3, "client", create)
    assert business_headers()["Authorization"] == "Bearer read-only-test-token"
    assert os.environ["STOCKX_ACCESS_TOKEN"] == "stale-environment-token"
    client.get_secret_value.assert_called_once_with(SecretId="existing-token-secret")
    assert create.call_args.args == ("secretsmanager",)
    config = create.call_args.kwargs["config"]
    assert (config.connect_timeout, config.read_timeout, config.retries["total_max_attempts"]) == (2, 4, 1)


def test_business_catalog_auth_failure_never_uses_stale_environment_token(monkeypatch):
    from mobile_app.catalog import CatalogError
    monkeypatch.setenv("STOCKX_API_KEY", "synthetic-api-key")
    monkeypatch.setenv("STOCKX_TOKEN_SECRET_ARN", "existing-token-secret")
    monkeypatch.setenv("STOCKX_ACCESS_TOKEN", "stale-environment-token")
    def failed(_):
        raise RuntimeError("private provider details")
    with pytest.raises(CatalogError, match="No token was refreshed") as exc:
        business_headers(token_reader=failed)
    assert "private" not in str(exc.value)


def test_business_wires_same_optional_source_for_barcode_and_style_and_closes_it(monkeypatch):
    from unittest.mock import Mock
    from services import credentials, database
    from mobile_app import market_queue, server
    from mobile_app.catalog import StockxCatalog
    from mobile_app.market_search import StockxStyleMarketSearch
    import waitress
    settings(monkeypatch)
    engine = SimpleNamespace(dispose=Mock())
    market = SimpleNamespace(close=Mock())
    monkeypatch.setattr(database, "create_engine_for_url", lambda _: engine)
    monkeypatch.setattr(credentials, "_read_secret", lambda _: {"session_key": "synthetic-key-" * 8})
    monkeypatch.setattr(market_queue, "configured_market", lambda: market)
    original = server.create_app
    captured = {}
    def create(**kwargs):
        captured.update(kwargs)
        return original(**kwargs)
    monkeypatch.setattr(server, "create_app", create)
    monkeypatch.setattr(waitress, "create_server", lambda *_, **__: SimpleNamespace(
        run=lambda: None, close=lambda: None, asyncore=SimpleNamespace(close_all=lambda **_: None), _map={},
        task_dispatcher=SimpleNamespace(shutdown=lambda: None)))
    runtime = start_business_app()
    try:
        assert captured["market"] is market
        assert isinstance(captured["market_search"], StockxStyleMarketSearch)
        assert captured["market_search"].seller_market is market
        assert captured["market_search"].inventory_lookup.__self__ is captured["inventory_browser"]
        assert isinstance(captured["catalog"], StockxCatalog)
        assert captured["catalog"].headers_fn is business_headers
        assert captured["market_search"].read_json.__self__.headers_fn is business_headers
    finally:
        runtime.close()
    market.close.assert_called_once()
    engine.dispose.assert_called_once()


def test_shared_source_history_requires_explicit_business_factory_injection(monkeypatch):
    from unittest.mock import Mock
    from services import credentials, database
    from mobile_app.source_history import PostgresSourceHistory
    import waitress

    settings(monkeypatch)
    engines = []
    def engine_for_url(_):
        engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"),
                                 url=SimpleNamespace(database="synthetic"), dispose=Mock())
        engines.append(engine)
        return engine
    monkeypatch.setattr(database, "create_engine_for_url", engine_for_url)
    monkeypatch.setattr(credentials, "_read_secret", lambda _: {"session_key": "synthetic-key-" * 8})
    monkeypatch.setattr(waitress, "create_server", lambda *_, **__: SimpleNamespace(
        run=lambda: None, close=lambda: None, asyncore=SimpleNamespace(close_all=lambda **_: None), _map={},
        task_dispatcher=SimpleNamespace(shutdown=lambda: None)))

    default = start_business_app()
    try:
        assert default.source_scans.history is None
    finally:
        default.close()
    assert engines[0].dispose.call_count == 1

    seen = []
    def inject(engine):
        seen.append(engine)
        return PostgresSourceHistory(engine, scope="shared_backend")
    explicit = start_business_app(source_history_factory=inject)
    try:
        assert seen == [engines[1]]
        assert explicit.source_scans.history.engine is engines[1]
        assert explicit.source_scans.history.scope == "shared_backend"
    finally:
        explicit.close()
    assert engines[1].dispose.call_count == 1
