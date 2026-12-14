"""Production alert settings and device approval for the standalone app."""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from mobile_app import production_push_setup as setup
from services.database_tables import push_subscriptions


def test_alerts_are_off_by_default_and_need_the_production_scope(monkeypatch):
    monkeypatch.delenv("INVENTORYIQ_PUSH_ENABLED", raising=False)
    assert setup.configured_push_config() is None
    monkeypatch.setenv("INVENTORYIQ_PUSH_ENABLED", "1")
    monkeypatch.setenv("INVENTORYIQ_PUSH_SCOPE", "isolated_test")
    with pytest.raises(ValueError):
        setup.configured_push_config()
    monkeypatch.setenv("INVENTORYIQ_PUSH_SCOPE", "production_prepared")
    monkeypatch.setenv("INVENTORYIQ_PUSH_PUBLIC_KEY", "not-a-key")
    with pytest.raises(ValueError):
        setup.configured_push_config()


def _engine(rows):
    engine = create_engine("sqlite://")
    push_subscriptions.create(engine)
    with engine.begin() as connection:
        for index, (owner, active) in enumerate(rows):
            connection.execute(push_subscriptions.insert().values(
                id=f"id-{index}", endpoint=f"https://push.example.test/{index}", owner=owner,
                p256dh="key", auth="auth", active=active, created_at="2026-11-17", updated_at="2026-11-17"))
    return engine


def test_only_one_owners_active_devices_are_approved():
    assert setup.approved_devices(_engine([])) == (None, frozenset())
    owner, endpoints = setup.approved_devices(_engine([("owner", True), ("owner", True), ("owner", False)]))
    assert owner == "owner" and endpoints == {"https://push.example.test/0", "https://push.example.test/1"}
    assert setup.approved_devices(_engine([("a", True), ("b", True)])) == (None, frozenset())


def test_factory_starts_without_a_device_and_needs_contact_and_secret(monkeypatch):
    import base64
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from mobile_app.push_subscriptions import PushConfig
    from mobile_app import registered_push_runtime
    monkeypatch.delenv("INVENTORYIQ_PUSH_CONTACT", raising=False)
    with pytest.raises(ValueError):
        setup.push_runtime_factory(object())
    monkeypatch.setenv("INVENTORYIQ_PUSH_CONTACT", "mailto:owner@example.test")
    monkeypatch.setenv("INVENTORYIQ_PUSH_SECRET_ARN", "arn:aws:secretsmanager:ca-central-1:1:secret:x")
    key = ec.generate_private_key(ec.SECP256R1())
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
    public = base64.urlsafe_b64encode(key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)).decode().rstrip("=")
    read = []
    monkeypatch.setattr(registered_push_runtime, "RegisteredDevicePushRuntime", lambda **kwargs: kwargs)
    create = setup.push_runtime_factory(PushConfig(enabled=True, public_key=public),
        read_secret=lambda arn: (read.append(arn) or {"vapid_private_key": private}))
    engine = _engine([])
    assert create(SimpleNamespace(engine=engine))["engine"] is engine and len(read) == 1
    with pytest.raises(ValueError):
        setup.push_runtime_factory(PushConfig(enabled=True, public_key=public),
            read_secret=lambda _: {"vapid_private_key": "invalid"})(SimpleNamespace(engine=engine))


def test_handoff_json_setting_is_parsed_like_the_file(monkeypatch):
    from mobile_app import runner, standalone_handoff
    handoff = {"old_owner_stopped": True, "jobs_to_start": ["inventory_daily"], "order_poll_policy_reviewed": False,
               "previous_order_poll_at": None, "live_repricing_approved": False, "purchase_intake_approved": False,
               "app_workflows_approved": True, "reviewed_by": "owner", "reviewed_at": "2026-11-17"}
    monkeypatch.delenv("INVENTORYIQ_HANDOFF_FILE", raising=False)
    monkeypatch.delenv("INVENTORYIQ_PUSH_ENABLED", raising=False)
    monkeypatch.setenv("INVENTORYIQ_HANDOFF_JSON", json.dumps(handoff))
    monkeypatch.setattr("signal.signal", lambda *_: None)
    seen = {}
    monkeypatch.setattr(runner, "run", lambda stop, **kwargs: seen.update(kwargs))
    standalone_handoff.main()
    assert seen["production_handoff"].app_workflows_approved is True and "push_config" not in seen
    monkeypatch.setenv("INVENTORYIQ_HANDOFF_FILE", "handoff.json")
    with pytest.raises(ValueError, match="not both"):
        standalone_handoff.main()
