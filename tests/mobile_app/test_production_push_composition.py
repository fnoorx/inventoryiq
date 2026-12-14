"""Prepared push composition uses local PostgreSQL temp tables and fake transport."""

import base64
import hashlib
import os
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from mobile_app.production_job_runtime import EXPECTED_REVISION
from mobile_app.production_push_composition import build_prepared_push_runtime
from mobile_app.push_subscriptions import PushConfig


POSTGRES_URL = os.getenv("TEST_POSTGRES_DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(not POSTGRES_URL, reason="local PostgreSQL test URL is not configured")
OWNER = "reviewed-owner"
DEVICE = "https://web.push.apple.com/reviewed-device"
OTHER_DEVICE = "https://web.push.apple.com/unreviewed-device"


def key_pair():
    private = ec.generate_private_key(ec.SECP256R1())
    pem = private.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode("ascii")
    public = private.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return pem, base64.urlsafe_b64encode(public).decode("ascii").rstrip("=")


@pytest.fixture
def prepared():
    engine = create_engine(POSTGRES_URL, poolclass=StaticPool)
    with engine.begin() as connection:
        connection.execute(text("CREATE TEMP TABLE alembic_version (version_num text NOT NULL)"))
        connection.execute(text("INSERT INTO alembic_version VALUES (:version)"),
                           {"version": EXPECTED_REVISION})
        connection.execute(text("""CREATE TEMP TABLE push_subscriptions (
            id text PRIMARY KEY, endpoint text NOT NULL, owner text NOT NULL,
            active boolean NOT NULL, routine_enabled boolean NOT NULL, category_preferences text
        )"""))
        connection.execute(text("""INSERT INTO push_subscriptions
            (id, endpoint, owner, active, routine_enabled)
            VALUES (:id, :endpoint, :owner, true, false)"""),
            {"id": hashlib.sha256(DEVICE.encode()).hexdigest(),
             "endpoint": DEVICE, "owner": OWNER})
    private, public = key_pair()
    calls = []
    def fake_send(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(status_code=201)
    options = dict(owner=OWNER, approved_endpoints=frozenset({DEVICE}),
                   app_push_config=PushConfig(enabled=True, public_key=public),
                   vapid_private_key=private, contact="mailto:test@example.test",
                   previous_dispatcher_stopped=True, send=fake_send)
    try:
        yield SimpleNamespace(engine=engine), options, calls
    finally:
        engine.dispose()


def test_binds_exact_owner_devices_and_key_without_start_or_send(prepared):
    web, options, calls = prepared
    runtime = build_prepared_push_runtime(web, **options)
    assert runtime._store.engine is web.engine
    assert runtime._store.owner == OWNER
    assert runtime._store.enabled is True
    assert runtime._store.routine_enabled is False
    assert runtime._store.approved_subscription_ids == {
        hashlib.sha256(DEVICE.encode()).hexdigest()}
    assert runtime.last_status == "stopped"
    assert runtime._thread is None and calls == []
    assert options["vapid_private_key"] not in repr(runtime)


def test_no_handoff_or_unreviewed_device_never_builds_dispatcher(prepared):
    web, options, calls = prepared
    with pytest.raises(ValueError, match="previous push dispatcher"):
        build_prepared_push_runtime(web, **{**options, "previous_dispatcher_stopped": False})
    with pytest.raises(ValueError, match="not active"):
        build_prepared_push_runtime(web, **{**options,
            "approved_endpoints": frozenset({DEVICE, OTHER_DEVICE})})
    with pytest.raises(ValueError, match="not active"):
        build_prepared_push_runtime(web, **{**options, "owner": "other-owner"})
    assert calls == []


def test_key_mismatch_and_disabled_app_fail_closed(prepared):
    web, options, calls = prepared
    wrong_private, _ = key_pair()
    with pytest.raises(ValueError, match="VAPID key pair"):
        build_prepared_push_runtime(web, **{**options, "vapid_private_key": wrong_private})
    with pytest.raises(ValueError, match="app must expose"):
        build_prepared_push_runtime(web, **{**options, "app_push_config": PushConfig()})
    assert calls == []


def test_old_schema_or_non_postgres_engine_cannot_build(prepared, monkeypatch):
    web, options, calls = prepared
    with web.engine.begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num='old'"))
    with pytest.raises(ValueError, match="reviewed schema"):
        build_prepared_push_runtime(web, **options)
    with pytest.raises(ValueError, match="PostgreSQL engine"):
        build_prepared_push_runtime(SimpleNamespace(engine=None), **options)
    assert calls == []


def test_invalid_option_never_exposes_secret(prepared):
    web, options, calls = prepared
    with pytest.raises(ValueError, match="callable push transport") as error:
        build_prepared_push_runtime(web, **{**options, "send": "not callable"})
    assert options["vapid_private_key"] not in str(error.value)
    assert calls == []
