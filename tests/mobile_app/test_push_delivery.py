import base64
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
import sqlite3
from threading import Event
import uuid

import pytest
from alembic import command
from alembic.config import Config
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import create_engine, event as sqlalchemy_event, inspect, select
from sqlalchemy.engine import make_url

from mobile_app.push_delivery import PushDeliveryStore, enqueue_activity_push
from mobile_app.push_subscriptions import PushSubscriptionStore
from mobile_app.web_push import PushResult, WebPushSender, action_payload
from services.activity_events import ActivityStore, record_activity
from services.database_tables import activity_events, metadata, push_deliveries, push_subscriptions
from services import database_schema


class Clock:
    value = datetime(2026, 11, 14, 12, tzinfo=timezone.utc)

    def __call__(self):
        return self.value


class Sender:
    def __init__(self, result=PushResult("accepted", 201)):
        self.result, self.calls = result, []

    def send_action(self, subscription):
        self.calls.append(subscription)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


def subscription(device="one"):
    public = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    encode = lambda value: base64.urlsafe_b64encode(value).decode().rstrip("=")
    return {"endpoint": f"https://web.push.apple.com/{device}",
            "keys": {"p256dh": encode(public), "auth": encode(b"0123456789abcdef")}}


@pytest.fixture
def setup(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'delivery.db').as_posix()}")
    metadata.create_all(engine)
    clock, sender = Clock(), Sender()
    subscriptions = PushSubscriptionStore(engine, now=clock)
    device = subscription()
    subscriptions.upsert("owner-a", device)
    store = PushDeliveryStore(engine, owner="owner-a", sender=sender, enabled=True, now=clock)
    yield engine, store, subscriptions, device, sender, clock
    engine.dispose()


def event(engine, *, status="needs_review", key="one"):
    return ActivityStore(engine).record(event_key=key, kind="test", status=status, severity="warning",
        title="Private product", summary="Private sale 123", detail="Private cost 19.99", action_url="/activity")


def rows(engine, table=push_deliveries):
    with engine.connect() as connection:
        return [dict(row) for row in connection.execute(select(table)).mappings()]


def test_durable_idempotency_multiple_devices_and_explicit_owner(setup):
    engine, store, subscriptions, device, sender, clock = setup
    subscriptions.upsert("owner-a", subscription("two"))
    subscriptions.upsert("owner-b", subscription("foreign"))
    subscriptions.upsert("owner-a", subscription("revoked"))
    subscriptions.revoke("owner-a", "https://web.push.apple.com/revoked")
    item = event(engine)
    assert store.enqueue(item["id"]) == 2
    before = rows(engine)
    assert store.enqueue(item["id"]) == 0
    assert rows(engine) == before
    assert {row["owner"] for row in before} == {"owner-a"}
    other = PushDeliveryStore(engine, owner="owner-b", sender=sender, enabled=True, now=clock)
    assert other.dispatch_one() == "idle"
    restarted = PushDeliveryStore(engine, owner="owner-a", sender=sender, enabled=True, now=clock)
    assert restarted.dispatch_one() == "accepted"
    assert restarted.dispatch_one() == "accepted"
    assert restarted.dispatch_one() == "idle"
    assert store.enqueue(item["id"]) == 0
    assert len(sender.calls) == 2
    assert rows(engine, activity_events)[0] == item


def test_prepared_device_allowlist_limits_enqueue_and_cancels_other_queued_intents(setup):
    engine, _, subscriptions, device, sender, clock = setup
    subscriptions.upsert("owner-a", subscription("second"))
    restricted = PushDeliveryStore(engine, owner="owner-a", sender=sender, enabled=True,
                                   approved_endpoints=frozenset({device["endpoint"]}), now=clock)
    first = event(engine, key="restricted")
    assert restricted.enqueue(first["id"]) == 1
    assert restricted.dispatch_one() == "accepted"
    second = event(engine, key="unrestricted")
    with engine.begin() as connection:
        assert enqueue_activity_push(connection, event_id=second["id"],
                                     owner="owner-a", now=clock()) == 2
    assert {restricted.dispatch_one(), restricted.dispatch_one()} == {"accepted", "cancelled"}
    assert len(sender.calls) == 2
    assert {call["endpoint"] for call in sender.calls} == {device["endpoint"]}


@pytest.mark.parametrize("status", ["started", "completed", "succeeded", "skipped"])
def test_routine_activity_never_enqueued(setup, status):
    engine, store, _, _, sender, _ = setup
    assert store.enqueue(event(engine, status=status)["id"]) == 0
    assert rows(engine) == []
    assert store.dispatch_one() == "idle"
    assert sender.calls == []


@pytest.mark.parametrize("status", ["completed", "succeeded", "skipped"])
def test_routine_opt_in_targets_only_exact_consented_device(setup, status):
    engine, _, subscriptions, device, sender, clock = setup
    second = subscription("second")
    subscriptions.upsert("owner-a", second)
    subscriptions.upsert("owner-b", subscription("foreign"))
    device_id = hashlib.sha256(device["endpoint"].encode()).hexdigest()
    subscriptions.set_routine("owner-a", device["endpoint"], True)
    store = PushDeliveryStore(engine, owner="owner-a", sender=sender, enabled=True,
                              routine_enabled=True, now=clock)
    item = event(engine, status=status)
    assert store.enqueue(item["id"]) == 1
    assert store.enqueue(item["id"]) == 0
    assert {row["subscription_id"] for row in rows(engine)} == {device_id}
    assert store.dispatch_one() == "accepted"
    assert sender.calls[0]["endpoint"] == device["endpoint"]


def test_routine_opt_in_never_sends_started_or_revoked_device(setup):
    engine, _, subscriptions, device, sender, clock = setup
    subscriptions.set_routine("owner-a", device["endpoint"], True)
    store = PushDeliveryStore(engine, owner="owner-a", sender=sender, enabled=True,
                              routine_enabled=True, now=clock)
    assert store.enqueue(event(engine, status="started")["id"]) == 0
    item = event(engine, status="succeeded", key="routine")
    assert store.enqueue(item["id"]) == 1
    subscriptions.revoke("owner-a", device["endpoint"])
    assert store.dispatch_one() == "cancelled"
    assert sender.calls == []
    assert store.enqueue(event(engine, status="succeeded", key="later")["id"]) == 0


def test_routine_queue_is_cancelled_if_dispatcher_no_longer_has_device_opt_in(setup):
    engine, _, subscriptions, device, sender, clock = setup
    subscriptions.set_routine("owner-a", device["endpoint"], True)
    opted_in = PushDeliveryStore(engine, owner="owner-a", sender=sender, enabled=True,
                                 routine_enabled=True, now=clock)
    assert opted_in.enqueue(event(engine, status="succeeded")["id"]) == 1
    subscriptions.set_routine("owner-a", device["endpoint"], False)
    assert opted_in.dispatch_one() == "cancelled"
    assert sender.calls == []


def test_routine_feature_switch_requires_explicit_boolean(setup):
    engine, _, _, _, sender, clock = setup
    for invalid in (None, [], "true", 1):
        with pytest.raises(ValueError, match="explicit boolean"):
            PushDeliveryStore(engine, owner="owner-a", sender=sender, enabled=True,
                              routine_enabled=invalid, now=clock)


def test_event_and_delivery_rollback_together(setup):
    engine, _, _, _, _, clock = setup
    with pytest.raises(RuntimeError):
        with engine.begin() as connection:
            item = record_activity(connection, event_key="atomic", kind="test", status="failed",
                                   severity="error", title="Failed", summary="Review")
            assert enqueue_activity_push(connection, event_id=item["id"], owner="owner-a", now=clock()) == 1
            raise RuntimeError("rollback")
    assert rows(engine) == []
    assert rows(engine, activity_events) == []


def test_default_off_and_missing_event_or_owner_fail_closed(setup):
    engine, store, _, _, sender, clock = setup
    store.enqueue(event(engine)["id"])
    disabled = PushDeliveryStore(engine, owner="owner-a", sender=sender, now=clock)
    before = rows(engine)
    assert disabled.dispatch_one() == "disabled"
    assert rows(engine) == before and sender.calls == []
    with pytest.raises(ValueError):
        store.enqueue(999)
    with pytest.raises(ValueError):
        PushDeliveryStore(engine, owner="", sender=sender)
    with pytest.raises(ValueError):
        PushDeliveryStore(engine, owner="owner-a", sender=sender, enabled="true")


def test_429_only_retries_at_bounded_backoff(setup):
    engine, store, _, _, sender, clock = setup
    sender.result = PushResult("failed", 429)
    store.enqueue(event(engine)["id"])
    for attempt in range(1, 5):
        assert store.dispatch_one() == ("retry" if attempt < 4 else "failed")
        assert rows(engine)[0]["attempts"] == attempt
        assert store.dispatch_one() == "idle"
        clock.value += timedelta(seconds=60 * 2 ** (attempt - 1))
    assert store.dispatch_one() == "idle"
    assert len(sender.calls) == 4


@pytest.mark.parametrize("result,expected", [
    (PushResult("failed"), "unknown"),
    (PushResult("failed", 503), "unknown"),
    (PushResult("failed", 408), "unknown"),
    (PushResult("failed", 403), "failed"),
    (PushResult("failed", 302), "unknown"),
    (PushResult("disabled"), "failed"),
    (RuntimeError("PRIVATE_TOKEN_PROVIDER_BODY"), "unknown"),
])
def test_ambiguous_and_permanent_failures_not_replayed(setup, result, expected, caplog):
    engine, store, _, _, sender, clock = setup
    sender.result = result
    store.enqueue(event(engine)["id"])
    assert store.dispatch_one() == expected
    clock.value += timedelta(days=1)
    assert store.dispatch_one() == "idle" and len(sender.calls) == 1
    assert "PRIVATE_TOKEN_PROVIDER_BODY" not in caplog.text
    assert "PRIVATE_TOKEN_PROVIDER_BODY" not in repr(rows(engine))


def test_transport_timeout_is_unknown_and_preserves_activity_without_replay(setup, caplog):
    engine, store, _, _, _, clock = setup
    calls = []
    def timeout(**kwargs):
        calls.append(kwargs)
        raise TimeoutError("PRIVATE_TOKEN_PROVIDER_BODY")
    store.sender = WebPushSender(enabled=True, private_key="synthetic",
                                 contact="mailto:test@example.test", send=timeout)
    item = event(engine)
    store.enqueue(item["id"])
    assert store.dispatch_one() == "unknown"
    clock.value += timedelta(days=1)
    assert store.dispatch_one() == "idle"
    assert len(calls) == 1
    assert rows(engine, activity_events)[0] == item
    assert "PRIVATE_TOKEN_PROVIDER_BODY" not in caplog.text + repr(rows(engine))


def test_crash_during_send_is_durable_and_never_replayed(setup):
    engine, store, _, _, sender, _ = setup
    sender.result = KeyboardInterrupt()
    store.enqueue(event(engine)["id"])
    with pytest.raises(KeyboardInterrupt):
        store.dispatch_one()
    assert rows(engine)[0]["state"] == "sending"
    assert store.dispatch_one() == "idle"
    with pytest.raises(ValueError):
        store.mark_interrupted_unknown(dispatcher_stopped=False)
    assert store.mark_interrupted_unknown(dispatcher_stopped=True) == 1
    assert rows(engine)[0]["state"] == "unknown"
    assert store.mark_interrupted_unknown(dispatcher_stopped=True) == 0
    assert store.dispatch_one() == "idle" and len(sender.calls) == 1


def test_concurrent_dispatch_cannot_claim_inflight_delivery(setup):
    engine, store, _, _, sender, clock = setup
    entered, release = Event(), Event()
    def hold_send(subscription):
        sender.calls.append(subscription)
        entered.set()
        assert release.wait(5)
        return PushResult("accepted", 201)
    sender.send_action = hold_send
    store.enqueue(event(engine)["id"])
    other = PushDeliveryStore(engine, owner="owner-a", sender=sender, enabled=True, now=clock)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(store.dispatch_one)
        try:
            assert entered.wait(5)
            assert executor.submit(other.dispatch_one).result(timeout=5) == "idle"
        finally:
            release.set()
        assert first.result(timeout=5) == "accepted"
    assert len(sender.calls) == 1


def test_acceptance_followed_by_db_failure_does_not_resend(setup):
    engine, store, _, _, sender, _ = setup
    store.enqueue(event(engine)["id"])
    def reject_result_write(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE push_deliveries") and "accepted" in parameters:
            raise RuntimeError("synthetic database interruption")
    sqlalchemy_event.listen(engine, "before_cursor_execute", reject_result_write)
    try:
        with pytest.raises(RuntimeError, match="synthetic database interruption"):
            store.dispatch_one()
    finally:
        sqlalchemy_event.remove(engine, "before_cursor_execute", reject_result_write)
    assert rows(engine)[0]["state"] == "sending"
    assert store.mark_interrupted_unknown(dispatcher_stopped=True) == 1
    assert store.dispatch_one() == "idle" and len(sender.calls) == 1


@pytest.mark.parametrize("change", ["revoke", "rotate"])
def test_consent_changes_cancel_queued_attempt(setup, change):
    engine, store, subscriptions, device, sender, _ = setup
    store.enqueue(event(engine)["id"])
    if change == "revoke":
        subscriptions.revoke("owner-a", device["endpoint"])
    else:
        subscriptions.upsert("owner-a", subscription())
    assert store.dispatch_one() == "cancelled" and sender.calls == []


@pytest.mark.parametrize("code", [404, 410])
def test_expired_subscription_disabled_and_remaining_work_cancelled(setup, code):
    engine, store, subscriptions, _, sender, _ = setup
    sender.result = PushResult("expired", code)
    store.enqueue(event(engine)["id"])
    store.enqueue(event(engine, key="two")["id"])
    assert store.dispatch_one() == "expired"
    assert subscriptions.active_for("owner-a") == []
    assert store.dispatch_one() == "cancelled" and len(sender.calls) == 1


def test_expired_old_attempt_does_not_disable_rotated_subscription(setup):
    engine, store, subscriptions, _, sender, _ = setup
    replacement = subscription()
    def rotate_during_send(_):
        subscriptions.upsert("owner-a", replacement)
        return PushResult("expired", 410)
    sender.send_action = rotate_during_send
    store.enqueue(event(engine)["id"])
    assert store.dispatch_one() == "expired"
    assert subscriptions.active_for("owner-a") == [replacement]


def test_payload_contains_no_business_details(setup):
    engine, store, _, _, _, _ = setup
    requests = []
    def send(**kwargs):
        requests.append(kwargs)
        return type("Response", (), {"status_code": 201})()
    store.sender = WebPushSender(enabled=True, private_key="synthetic", contact="mailto:test@example.test", send=send)
    store.enqueue(event(engine)["id"])
    assert store.dispatch_one() == "accepted"
    import json
    assert json.loads(requests[0]["data"]) == {"version": 1, "code": "generic", "event_id": 1}
    assert "Private" not in requests[0]["data"]
    assert "endpoint" not in rows(engine)[0] and "summary" not in rows(engine)[0]


def test_schema_upgrade_preserves_rows_and_matches_alembic(monkeypatch, tmp_path):
    path = tmp_path / "v12.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE preserved (id TEXT, value TEXT)")
        connection.execute("INSERT INTO preserved VALUES ('INV-000001', 'unchanged')")
        connection.execute("CREATE TABLE inventory_units (inventory_id TEXT PRIMARY KEY, discord_message_id TEXT UNIQUE)")
        connection.execute("CREATE TABLE label_scans (scan_id TEXT PRIMARY KEY, discord_message_id TEXT NOT NULL UNIQUE, discord_attachment_id TEXT NOT NULL)")
        connection.execute("PRAGMA user_version=12")
    database_schema.ensure_database_schema(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == database_schema.CURRENT_SCHEMA_VERSION
        assert connection.execute("SELECT * FROM preserved").fetchall() == [("INV-000001", "unchanged")]
        assert connection.execute("SELECT COUNT(*) FROM push_deliveries").fetchone()[0] == 0
        assert {row[1] for row in connection.execute("PRAGMA table_info(push_deliveries)")} == set(push_deliveries.c.keys())
    database_schema.ensure_database_schema(path)
    config = Config(output_buffer=StringIO())
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "migrations"))
    migrated = tmp_path / "alembic.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{migrated.as_posix()}")
    command.upgrade(config, "head")
    engine = create_engine(f"sqlite:///{migrated.as_posix()}")
    try:
        assert {column["name"] for column in inspect(engine).get_columns("push_deliveries")} == set(push_deliveries.c.keys())
        assert inspect(engine).get_pk_constraint("push_deliveries")["constrained_columns"] == ["event_id", "subscription_id"]
    finally:
        engine.dispose()
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://test:test@127.0.0.1/synthetic")
    command.upgrade(config, "f92b6d4e10a7:g13a7c9e42b8", sql=True)
    sql = config.output_buffer.getvalue()
    assert "CREATE TABLE push_deliveries" in sql
    assert "PRIMARY KEY (event_id, subscription_id)" in sql


def test_postgres_enqueue_counts_inserted_rows_without_driver_rowcount():
    url = os.getenv("TEST_POSTGRES_DATABASE_URL", "").strip()
    if not url:
        pytest.skip("TEST_POSTGRES_DATABASE_URL is not configured")
    parsed = make_url(url)
    if (parsed.get_backend_name() != "postgresql" or parsed.host != "127.0.0.1"
            or parsed.port != 5432 or parsed.username != "inventoryiq"
            or parsed.password != "local-development-only"
            or not (parsed.database or "").startswith("inventoryiq")):
        pytest.fail("Use a disposable local inventoryiq PostgreSQL database")
    engine = create_engine(url)
    try:
        with engine.connect() as connection, connection.begin() as transaction:
            identity = hashlib.sha256(uuid.uuid4().bytes).hexdigest()
            owner = f"test-{identity}"
            timestamp = datetime.now(timezone.utc).isoformat()
            connection.execute(push_subscriptions.insert().values(
                id=identity, endpoint=f"https://web.push.apple.com/{identity}", owner=owner,
                p256dh="synthetic-public", auth="synthetic-auth", active=True,
                routine_enabled=True,
                created_at=timestamp, updated_at=timestamp,
            ))
            event_row = record_activity(connection, event_key=f"pg-test:{identity}", kind="test",
                                        status="failed", severity="error", title="Synthetic failure",
                                        summary="Synthetic local test")
            assert enqueue_activity_push(connection, event_id=event_row["id"], owner=owner) == 1
            assert enqueue_activity_push(connection, event_id=event_row["id"], owner=owner) == 0
            routine = record_activity(connection, event_key=f"pg-routine:{identity}", kind="test",
                                      status="succeeded", severity="info", title="Synthetic success",
                                      summary="No changes needed")
            assert enqueue_activity_push(connection, event_id=routine["id"], owner=owner) == 0
            assert enqueue_activity_push(connection, event_id=routine["id"], owner=owner,
                                         routine_enabled=True) == 1
            assert enqueue_activity_push(connection, event_id=routine["id"], owner=owner,
                                         routine_enabled=True) == 0
            transaction.rollback()
    finally:
        engine.dispose()
