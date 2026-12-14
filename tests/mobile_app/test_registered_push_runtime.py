"""The opt-in activity hook queues only new committed events."""
import pytest
from sqlalchemy import create_engine, select

from mobile_app.registered_push_runtime import enqueue_registered_activity
from services.activity_events import ActivityStore, record_activity
from services.database_tables import metadata, activity_events, push_deliveries, push_subscriptions


def _event(key):
    return dict(event_key=key, kind="test", status="failed", severity="error", title="Test", summary="Test")


def _device(connection, owner="owner", suffix="1"):
    connection.execute(push_subscriptions.insert().values(
        id=suffix * 64, owner=owner, endpoint="https://web.push.apple.com/" + suffix,
        p256dh="key", auth="auth", active=True, routine_enabled=False,
        created_at="2020-01-01T00:00:00+00:00", updated_at="2020-01-01T00:00:00+00:00"))


def test_hook_new_registration_rollback_duplicate_and_ambiguous_owner(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'activity.db').as_posix()}")
    metadata.create_all(engine)
    engine._inventoryiq_activity_push = enqueue_registered_activity
    store = ActivityStore(engine)
    store.record(**_event("before"))
    with engine.begin() as connection:
        _device(connection)
    store.record(**_event("after"))
    store.record(**_event("after"))
    with pytest.raises(RuntimeError):
        with engine.begin() as connection:
            record_activity(connection, **_event("rolled-back"))
            raise RuntimeError("rollback")
    with engine.begin() as connection:
        _device(connection, owner="other", suffix="2")
    store.record(**_event("ambiguous"))
    with engine.connect() as connection:
        assert len(connection.execute(select(push_deliveries)).all()) == 1
        assert len(connection.execute(select(activity_events)).all()) == 3


def test_hook_failure_is_isolated_and_does_not_repeat_on_duplicate(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'failure.db').as_posix()}")
    metadata.create_all(engine)
    calls = []
    def broken(connection, event):
        calls.append(event["id"])
        raise ValueError("private")
    engine._inventoryiq_activity_push = broken
    store = ActivityStore(engine)
    store.record(**_event("one"))
    store.record(**_event("one"))
    assert len(calls) == 1
    with engine.connect() as connection:
        assert len(connection.execute(select(activity_events)).all()) == 1


@pytest.fixture
def isolated_postgres_engine():
    """Retain a unique local test schema; never operate on default tables."""
    import os
    import uuid
    from sqlalchemy import text
    from sqlalchemy.engine import make_url
    from mobile_app.production_job_runtime import EXPECTED_REVISION

    url = os.getenv("TEST_POSTGRES_DATABASE_URL", "").strip()
    if not url:
        pytest.skip("local TEST_POSTGRES_DATABASE_URL is not configured")
    parsed = make_url(url)
    if (parsed.get_backend_name() != "postgresql" or parsed.host != "127.0.0.1"
            or parsed.port != 5432 or parsed.username != "inventoryiq"
            or parsed.password != "local-development-only"
            or not (parsed.database or "").startswith("inventoryiq")):
        pytest.fail("Use a disposable local inventoryiq PostgreSQL database")
    schema = "push_test_" + uuid.uuid4().hex
    admin = create_engine(url)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    admin.dispose()
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    metadata.create_all(engine, tables=[activity_events, push_subscriptions, push_deliveries])
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
        connection.execute(text("INSERT INTO alembic_version VALUES (:revision)"), {"revision": EXPECTED_REVISION})
    yield engine
    engine.dispose()


def test_postgres_dynamic_devices_transaction_dispatch_revoke_and_recovery(isolated_postgres_engine):
    import base64
    import hashlib
    import threading
    import time
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from sqlalchemy import update
    from mobile_app.push_subscriptions import PushSubscriptionStore
    from mobile_app.registered_push_runtime import RegisteredDevicePushRuntime
    from mobile_app.web_push import PushResult

    engine = isolated_postgres_engine
    entered, release = threading.Event(), threading.Event()

    class Sender:
        def __init__(self):
            self.calls = []

        def send_action(self, target):
            self.calls.append(target)
            if len(self.calls) == 1:
                entered.set()
                assert release.wait(5)
            return PushResult("accepted", 201)

    def device(name):
        public = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        encode = lambda raw: base64.urlsafe_b64encode(raw).decode().rstrip("=")
        return {"endpoint": f"https://web.push.apple.com/{name}",
                "keys": {"p256dh": encode(public), "auth": encode(b"0123456789abcdef")}}

    def states(event_id):
        with engine.connect() as connection:
            return {row.subscription_id: row.state for row in connection.execute(
                select(push_deliveries.c.subscription_id, push_deliveries.c.state).where(
                    push_deliveries.c.event_id == event_id))}

    def wait_for(predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if predicate():
                return
            threading.Event().wait(0.02)
        pytest.fail("Timed out waiting for local push dispatcher")

    sender = Sender()
    runtime = RegisteredDevicePushRuntime(engine=engine, sender=sender,
        previous_dispatcher_stopped=True, poll_seconds=0.01, max_backoff_seconds=0.05)
    subscriptions = PushSubscriptionStore(engine)
    activity = ActivityStore(engine)
    first, second = device("first"), device("second")
    runtime.start()
    try:
        before = activity.record(**_event("before-registration"))
        assert states(before["id"]) == {} and sender.calls == []
        subscriptions.upsert("owner", first)
        with pytest.raises(RuntimeError):
            with engine.begin() as connection:
                record_activity(connection, **_event("rolled-back"))
                raise RuntimeError("rollback")
        with engine.connect() as connection:
            assert connection.execute(select(activity_events).where(
                activity_events.c.event_key == "rolled-back")).first() is None
        first_event = activity.record(**_event("after-registration"))
        assert entered.wait(5)
        subscriptions.upsert("owner", second)
        next_event = activity.record(**_event("after-second-registration"))
        second_id = hashlib.sha256(second["endpoint"].encode()).hexdigest()
        assert states(next_event["id"])[second_id] == "pending"
        subscriptions.revoke("owner", second["endpoint"])
        release.set()
        wait_for(lambda: states(next_event["id"]).get(second_id) == "cancelled")
        wait_for(lambda: sorted(states(next_event["id"]).values()) == ["accepted", "cancelled"])
        wait_for(lambda: states(first_event["id"]) and
                 set(states(first_event["id"]).values()) == {"accepted"})
        assert all(call["endpoint"] != second["endpoint"] for call in sender.calls)
    finally:
        release.set()
        runtime.close()

    with engine.begin() as connection:
        connection.execute(update(push_deliveries).where(
            push_deliveries.c.event_id == first_event["id"]).values(state="sending"))
    previous_calls = len(sender.calls)
    restarted = RegisteredDevicePushRuntime(engine=engine, sender=sender,
        previous_dispatcher_stopped=True, poll_seconds=0.01, max_backoff_seconds=0.05)
    restarted.start()
    try:
        assert restarted.recovered_deliveries == 1
        assert set(states(first_event["id"]).values()) == {"unknown"}
        assert len(sender.calls) == previous_calls
    finally:
        restarted.close()
