import base64
from io import StringIO
import os
from pathlib import Path
import sqlite3
import time

import pytest
from alembic import command
from alembic.config import Config
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import create_engine, inspect, make_url, select
from sqlalchemy.pool import StaticPool

from mobile_app.business_auth import protect_business
from mobile_app.push_subscriptions import PushConfig, PushConflict, PushSubscriptionStore, PushUnavailable
from mobile_app.server import create_app
from services.database_tables import metadata, push_subscriptions
from services import database_schema

ORIGIN = "https://inventory.example.test"
HEADERS = {"Origin": ORIGIN, "X-Scan-Request": "1"}


@pytest.fixture
def subscription():
    key = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return {"endpoint": "https://web.push.apple.com/test-device", "keys": {
        "p256dh": base64.urlsafe_b64encode(key).decode().rstrip("="),
        "auth": base64.urlsafe_b64encode(b"0123456789abcdef").decode().rstrip("=")}}


@pytest.fixture
def store(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'push.db').as_posix()}")
    metadata.create_all(engine)
    yield PushSubscriptionStore(engine)
    engine.dispose()


def rows(store):
    with store.engine.connect() as connection:
        return [dict(row) for row in connection.execute(select(push_subscriptions)).mappings()]


def test_subscription_owner_idempotency_revocation_and_key_rotation(store, subscription):
    assert store.upsert("owner-a", subscription) == {"subscribed": True}
    assert store.preference("owner-a", subscription["endpoint"]) == {"subscribed": True, "routine_enabled": False}
    assert store.set_routine("owner-a", subscription["endpoint"], True)["routine_enabled"] is True
    assert store.preference("owner-a", subscription["endpoint"])["routine_enabled"] is True
    before = rows(store)
    assert store.upsert("owner-a", subscription) == {"subscribed": True}
    assert rows(store) == before
    with pytest.raises(PushConflict):
        store.upsert("owner-b", subscription)
    store.revoke("owner-b", subscription["endpoint"])
    assert rows(store) == before
    assert store.active_for("owner-b") == []
    assert store.active_for("owner-a") == [subscription]
    store.revoke("owner-a", subscription["endpoint"])
    revoked = rows(store)
    assert revoked[0]["routine_enabled"] is False
    store.revoke("owner-a", subscription["endpoint"])
    assert rows(store) == revoked
    assert store.active_for("owner-a") == []
    subscription["keys"]["auth"] = base64.urlsafe_b64encode(b"fedcba9876543210").decode().rstrip("=")
    store.upsert("owner-a", subscription)
    assert rows(store)[0]["created_at"] == before[0]["created_at"]
    assert rows(store)[0]["routine_enabled"] is False
    assert store.active_for("owner-a") == [subscription]


def test_routine_preference_is_owner_bound_and_requires_active_device(store, subscription):
    assert store.preference("owner-a", subscription["endpoint"]) == {"subscribed": False, "routine_enabled": False}
    store.upsert("owner-a", subscription)
    with pytest.raises(PushConflict):
        store.set_routine("owner-b", subscription["endpoint"], True)
    assert store.preference("owner-b", subscription["endpoint"]) == {"subscribed": False, "routine_enabled": False}
    with pytest.raises(ValueError):
        store.set_routine("owner-a", subscription["endpoint"], "true")
    assert store.set_routine("owner-a", subscription["endpoint"], True) == {"subscribed": True, "routine_enabled": True}
    assert store.set_routine("owner-a", subscription["endpoint"], True) == {"subscribed": True, "routine_enabled": True}
    assert store.set_routine("owner-a", subscription["endpoint"], False) == {"subscribed": True, "routine_enabled": False}
    store.revoke("owner-a", subscription["endpoint"])
    with pytest.raises(PushConflict):
        store.set_routine("owner-a", subscription["endpoint"], True)


def protected_app(store, subscription, enabled=True):
    app = create_app(push_config=PushConfig(enabled=enabled, public_key=subscription["keys"]["p256dh"]),
                     push_store=store)
    protect_business(app, origin=ORIGIN,
        issuer="https://cognito-idp.ca-central-1.amazonaws.com/ca-central-1_Test123", client_id="testclient123",
        allowed_emails=["owner@example.test"], session_key="synthetic-session-key" * 4)
    return app


def signin(client, owner="owner-a", until=None):
    with client.session_transaction(base_url=ORIGIN) as saved:
        saved["business_user"] = owner
        saved["business_until"] = until if until is not None else time.time() + 60


def test_settings_category_api_preserves_defaults_and_owner_binding(store, subscription):
    app = protected_app(store, subscription)
    client = app.test_client()
    assert client.get("/settings", base_url=ORIGIN).status_code == 302
    signin(client)
    assert b"Notifications" in client.get("/settings", base_url=ORIGIN).data
    assert b"push-consent" not in client.get("/activity", base_url=ORIGIN).data
    endpoint = subscription["endpoint"]
    store.upsert("owner-a", subscription)
    store.set_routine("owner-a", endpoint, True)
    path = "/api/push/categories"
    body = {"endpoint": endpoint, "code": "scan", "enabled": False}
    assert client.put(path, base_url=ORIGIN, json=body).status_code == 403
    for invalid in ([], "unlisted"):
        assert client.put(path, base_url=ORIGIN, headers=HEADERS,
                          json={**body, "code": invalid}).status_code == 400
    response = client.put(path, base_url=ORIGIN, headers=HEADERS, json=body)
    assert response.status_code == 200
    assert response.json["categories"]["scan"] is False
    assert response.json["categories"]["digest"] is True
    store.upsert("owner-a", subscription)
    assert client.post(path, base_url=ORIGIN, headers=HEADERS,
                       json={"endpoint": endpoint}).json == response.json
    signin(client, owner="owner-b")
    assert client.put(path, base_url=ORIGIN, headers=HEADERS, json=body).status_code == 409
    assert client.post(path, base_url=ORIGIN, headers=HEADERS,
                       json={"endpoint": endpoint}).json == {"subscribed": False, "categories": {}}


def test_authentication_origin_size_and_owner_binding(store, subscription):
    app = protected_app(store, subscription)
    client = app.test_client()
    assert client.get("/api/push/config", base_url=ORIGIN, headers=HEADERS).status_code == 401
    assert client.put("/api/push/preferences", base_url=ORIGIN, headers=HEADERS,
                      json={"endpoint": subscription["endpoint"], "routine_enabled": True}).status_code == 401
    assert client.get("/service-worker.js", base_url=ORIGIN).status_code == 302
    signin(client)
    config = client.get("/api/push/config", base_url=ORIGIN, headers=HEADERS)
    assert config.json == {"enabled": True, "public_key": subscription["keys"]["p256dh"]}
    worker = client.get("/service-worker.js", base_url=ORIGIN)
    assert worker.status_code == 200 and worker.headers["Service-Worker-Allowed"] == "/"
    for headers in [{}, {"X-Scan-Request": "1"}, {"X-Scan-Request": "1", "Origin": "null"},
                    {**HEADERS, "Origin": "https://evil.test"}, {**HEADERS, "Sec-Fetch-Site": "cross-site"}]:
        assert client.post("/api/push/subscriptions", base_url=ORIGIN, headers=headers,
                           json={"subscription": subscription}).status_code == 403
    assert rows(store) == []
    assert client.post("/api/push/subscriptions", base_url=ORIGIN, headers=HEADERS,
                       json={"subscription": subscription, "owner": "owner-b"}).status_code == 400
    assert client.post("/api/push/subscriptions", base_url=ORIGIN, headers=HEADERS,
                       json={"subscription": "x" * 4096}).status_code == 400
    for body, headers in (({"endpoint": subscription["endpoint"], "routine_enabled": True}, {}),
                          ({"endpoint": subscription["endpoint"], "routine_enabled": "true"}, HEADERS),
                          ({"endpoint": subscription["endpoint"], "routine_enabled": True, "owner": "owner-a"}, HEADERS)):
        assert client.put("/api/push/preferences", base_url=ORIGIN, headers=headers,
                          json=body).status_code in (400, 403)
    result = client.post("/api/push/subscriptions", base_url=ORIGIN, headers=HEADERS,
                         json={"subscription": subscription})
    assert result.json == {"subscribed": True}
    assert rows(store)[0]["owner"] == "owner-a"
    pref = client.post("/api/push/preferences", base_url=ORIGIN, headers=HEADERS,
                       json={"endpoint": subscription["endpoint"]})
    assert pref.json == {"subscribed": True, "routine_enabled": False}
    assert client.put("/api/push/preferences", base_url=ORIGIN, headers=HEADERS,
                      json={"endpoint": subscription["endpoint"], "routine_enabled": True}).json == {
                          "subscribed": True, "routine_enabled": True}
    assert client.post("/api/push/preferences", base_url=ORIGIN, headers=HEADERS,
                       json={"endpoint": subscription["endpoint"]}).json["routine_enabled"] is True
    signin(client, "owner-b")
    assert client.post("/api/push/subscriptions", base_url=ORIGIN, headers=HEADERS,
                       json={"subscription": subscription}).status_code == 409
    assert client.delete("/api/push/subscriptions", base_url=ORIGIN, headers=HEADERS,
                         json={"endpoint": subscription["endpoint"]}).json == {"subscribed": False}
    assert rows(store)[0]["active"] is True
    assert client.post("/api/push/preferences", base_url=ORIGIN, headers=HEADERS,
                       json={"endpoint": subscription["endpoint"]}).json == {
                           "subscribed": False, "routine_enabled": False}
    assert client.put("/api/push/preferences", base_url=ORIGIN, headers=HEADERS,
                      json={"endpoint": subscription["endpoint"], "routine_enabled": True}).status_code == 409
    signin(client, until=0)
    assert client.get("/api/push/config", base_url=ORIGIN, headers=HEADERS).status_code == 401


def test_disabled_and_preview_never_write(store, subscription):
    app = protected_app(store, subscription, enabled=False)
    client = app.test_client(); signin(client)
    assert client.get("/api/push/config", base_url=ORIGIN, headers=HEADERS).json == {"enabled": False}
    assert client.post("/api/push/subscriptions", base_url=ORIGIN, headers=HEADERS,
                       json={"subscription": subscription}).status_code == 503
    assert client.put("/api/push/preferences", base_url=ORIGIN, headers=HEADERS,
                      json={"endpoint": subscription["endpoint"], "routine_enabled": True}).status_code == 503
    preview = create_app(push_config=PushConfig(enabled=True, public_key=subscription["keys"]["p256dh"]), push_store=store)
    preview.secret_key = "synthetic-preview"
    client = preview.test_client(); signin(client)
    assert client.get("/api/push/config", base_url=ORIGIN, headers=HEADERS).status_code == 503
    assert client.post("/api/push/subscriptions", base_url=ORIGIN, headers=HEADERS,
                       json={"subscription": subscription}).status_code == 503
    assert client.put("/api/push/preferences", base_url=ORIGIN, headers=HEADERS,
                      json={"endpoint": subscription["endpoint"], "routine_enabled": True}).status_code == 503
    assert rows(store) == []


def test_missing_schema_does_not_initialize_and_errors_hide_credentials(tmp_path, subscription):
    engine = create_engine(f"sqlite:///{(tmp_path / 'old.db').as_posix()}")
    store = PushSubscriptionStore(engine)
    try:
        with pytest.raises(PushUnavailable):
            store.upsert("owner", subscription)
        app = protected_app(store, subscription)
        client = app.test_client(); signin(client)
        assert client.get("/api/push/config", base_url=ORIGIN, headers=HEADERS).status_code == 503
        assert inspect(engine).get_table_names() == []
        def fail(*args):
            raise RuntimeError("SECRET_ENDPOINT_TOKEN")
        store.upsert = fail
        response = client.post("/api/push/subscriptions", base_url=ORIGIN, headers=HEADERS, json={"subscription": subscription})
        assert response.status_code == 503 and "SECRET" not in response.text
    finally:
        engine.dispose()


def test_sqlite_v12_and_alembic_add_only_subscription_schema(monkeypatch, tmp_path):
    # Upgrade copied/synthetic v11 tables only; never open the preview or business DB.
    path = tmp_path / "sqlite-v11.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE preserved (id TEXT, value TEXT)")
        connection.execute("INSERT INTO preserved VALUES ('INV-000001', 'unchanged')")
        connection.execute("CREATE TABLE inventory_units (inventory_id TEXT PRIMARY KEY, discord_message_id TEXT UNIQUE)")
        connection.execute("CREATE TABLE label_scans (scan_id TEXT PRIMARY KEY, discord_message_id TEXT NOT NULL UNIQUE, discord_attachment_id TEXT NOT NULL)")
        connection.execute("PRAGMA user_version=11")
    database_schema.ensure_database_schema(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == database_schema.CURRENT_SCHEMA_VERSION
        assert connection.execute("SELECT * FROM preserved").fetchall() == [("INV-000001", "unchanged")]
        assert connection.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0] == 0
    database_schema.ensure_database_schema(path)
    config = Config(output_buffer=StringIO())
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "migrations"))
    migrated = tmp_path / "alembic.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{migrated.as_posix()}")
    command.upgrade(config, "head")
    with sqlite3.connect(migrated) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "r24fa0b98e6c"
        assert {row[1] for row in connection.execute("PRAGMA table_info(push_subscriptions)")} == set(push_subscriptions.c.keys())
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://test:test@127.0.0.1/synthetic")
    command.upgrade(config, "e61a8c2d90b3:f92b6d4e10a7", sql=True)
    assert "CREATE TABLE push_subscriptions" in config.output_buffer.getvalue()


def test_existing_device_stays_actionable_only_across_both_local_migration_paths(monkeypatch, tmp_path, subscription):
    config = Config(output_buffer=StringIO())
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "migrations"))
    path = tmp_path / "prior-head.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path.as_posix()}")
    command.upgrade(config, "h24b8d0f53c9")
    old = ("synthetic-id", subscription["endpoint"], "owner-a", subscription["keys"]["p256dh"],
           subscription["keys"]["auth"], 1, "created", "updated")
    with sqlite3.connect(path) as connection:
        connection.execute("""INSERT INTO push_subscriptions
            (id, endpoint, owner, p256dh, auth, active, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?)""", old)
        before = connection.execute("SELECT * FROM push_subscriptions").fetchone()
    command.upgrade(config, "head")
    with sqlite3.connect(path) as connection:
        after = connection.execute("""SELECT id, endpoint, owner, p256dh, auth,
            active, created_at, updated_at, routine_enabled FROM push_subscriptions""").fetchone()
        assert after[:-1] == before and after[-1] == 0
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "r24fa0b98e6c"
    command.upgrade(config, "head")
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT routine_enabled FROM push_subscriptions").fetchone()[0] == 0

    # SQLite's direct schema path must preserve the same preexisting row.
    copied = tmp_path / "sqlite-v14.sqlite3"
    with sqlite3.connect(copied) as connection:
        connection.execute("""CREATE TABLE push_subscriptions (
            id TEXT PRIMARY KEY, endpoint TEXT UNIQUE, owner TEXT, p256dh TEXT,
            auth TEXT, active BOOLEAN, created_at TEXT, updated_at TEXT)""")
        connection.execute("INSERT INTO push_subscriptions VALUES (?,?,?,?,?,?,?,?)", old)
        connection.execute("CREATE TABLE inventory_units (inventory_id TEXT PRIMARY KEY, discord_message_id TEXT UNIQUE)")
        connection.execute("CREATE TABLE label_scans (scan_id TEXT PRIMARY KEY, discord_message_id TEXT NOT NULL UNIQUE, discord_attachment_id TEXT NOT NULL)")
        connection.execute("PRAGMA user_version=14")
    database_schema.ensure_database_schema(copied)
    with sqlite3.connect(copied) as connection:
        after = connection.execute("""SELECT id, endpoint, owner, p256dh, auth,
            active, created_at, updated_at, routine_enabled FROM push_subscriptions""").fetchone()
        assert after[:-1] == old and after[-1] == 0
        assert connection.execute("PRAGMA user_version").fetchone()[0] == database_schema.CURRENT_SCHEMA_VERSION


def test_local_postgres_device_preference_uses_temporary_table(subscription):
    url = os.getenv("TEST_POSTGRES_DATABASE_URL", "").strip()
    if not url:
        pytest.skip("local TEST_POSTGRES_DATABASE_URL is not configured")
    parsed = make_url(url)
    if (parsed.get_backend_name() != "postgresql" or parsed.host != "127.0.0.1"
            or parsed.port != 5432 or parsed.username != "inventoryiq"
            or parsed.password != "local-development-only"
            or not (parsed.database or "").startswith("inventoryiq")):
        pytest.fail("Use a disposable local inventoryiq PostgreSQL database")
    engine = create_engine(url, poolclass=StaticPool)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("""CREATE TEMP TABLE push_subscriptions (
                id TEXT PRIMARY KEY, endpoint TEXT NOT NULL UNIQUE, owner TEXT NOT NULL,
                p256dh TEXT NOT NULL, auth TEXT NOT NULL, active BOOLEAN NOT NULL,
                routine_enabled BOOLEAN NOT NULL DEFAULT FALSE, category_preferences TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            ) ON COMMIT PRESERVE ROWS""")
        store = PushSubscriptionStore(engine)
        assert store.upsert("owner-a", subscription) == {"subscribed": True}
        assert store.preference("owner-a", subscription["endpoint"])["routine_enabled"] is False
        assert store.set_routine("owner-a", subscription["endpoint"], True)["routine_enabled"] is True
        assert store.preference("owner-a", subscription["endpoint"])["routine_enabled"] is True
        assert store.preference("owner-b", subscription["endpoint"])["subscribed"] is False
        store.revoke("owner-a", subscription["endpoint"])
        assert store.preference("owner-a", subscription["endpoint"])["routine_enabled"] is False
    finally:
        engine.dispose()
