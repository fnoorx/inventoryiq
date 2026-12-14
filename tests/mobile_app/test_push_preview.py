import base64

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import create_engine, select, update

from mobile_app.push_preview import build_preview_push_runtime, PreviewPushSender
from mobile_app.push_subscriptions import PushConfig, PushSubscriptionStore
from services.activity_events import ActivityStore
from services.database_tables import metadata, push_deliveries


@pytest.fixture
def preview(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'isolated.db').as_posix()}")
    metadata.create_all(engine)
    public = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    encode = lambda raw: base64.urlsafe_b64encode(raw).decode().rstrip("=")
    config = PushConfig(enabled=True, public_key=encode(public))
    subscriptions = PushSubscriptionStore(engine)
    endpoint = "https://web.push.apple.com/synthetic-preview"
    subscriptions.upsert("owner", {"endpoint": endpoint, "keys": {
        "p256dh": encode(public), "auth": encode(b"0123456789abcdef")}})
    options = dict(engine=engine, owner="owner", approved_endpoints=frozenset({endpoint}),
                   push_config=config, owner_lock_path=tmp_path / "push.lock", previous_owner_stopped=True)
    yield options, subscriptions, endpoint
    engine.dispose()


def test_explicit_preview_build_never_starts_or_sends(preview):
    options, _, _ = preview
    runtime = build_preview_push_runtime(**options)
    assert isinstance(runtime.outbox.sender, PreviewPushSender)
    assert runtime.outbox.sender.accepted_count == 0
    assert runtime._thread is None
    assert not options["owner_lock_path"].exists()


def test_routine_requires_both_switch_and_device_consent(preview):
    options, subscriptions, endpoint = preview
    runtime = build_preview_push_runtime(**options)
    event = ActivityStore(options["engine"]).record(event_key="routine", kind="test", status="completed",
        severity="info", title="Done", summary="Private details stay in Activity")
    assert runtime.outbox.enqueue(event["id"]) == 0
    runtime = build_preview_push_runtime(**options, routine_enabled=True)
    assert runtime.outbox.enqueue(event["id"]) == 0
    subscriptions.set_routine("owner", endpoint, True)
    assert runtime.outbox.enqueue(event["id"]) == 1
    subscriptions.set_routine("owner", endpoint, False)
    assert runtime.outbox.dispatch_one() == "cancelled"
    assert runtime.outbox.sender.accepted_count == 0


def test_fake_dispatch_recovery_does_not_repeat_unknown_send(preview):
    options, _, _ = preview
    runtime = build_preview_push_runtime(**options)
    event = ActivityStore(options["engine"]).record(event_key="failed", kind="test", status="failed",
        severity="error", title="Failure", summary="Open Activity")
    assert runtime.outbox.enqueue(event["id"]) == 1
    with options["engine"].begin() as connection:
        connection.execute(update(push_deliveries).values(state="sending", attempts=1))
    runtime.start()
    runtime.close()
    assert runtime.recovered_deliveries == 1
    assert runtime.outbox.sender.accepted_count == 0
    with options["engine"].connect() as connection:
        assert connection.execute(select(push_deliveries.c.state)).scalar_one() == "unknown"


def test_unreviewed_or_revoked_device_never_builds(preview):
    options, subscriptions, endpoint = preview
    subscriptions.revoke("owner", endpoint)
    with pytest.raises(ValueError, match="not active"):
        build_preview_push_runtime(**options)
    with pytest.raises(ValueError, match="not active"):
        build_preview_push_runtime(**{**options, "owner": "another-owner"})
