from datetime import datetime, timezone
from threading import Event

import pytest
from sqlalchemy import create_engine, event as sqlalchemy_event, select, update

from mobile_app.push_delivery import PushDeliveryStore
from mobile_app.push_runtime import IsolatedPushRuntime
from mobile_app.web_push import PushResult
from services.activity_events import ActivityStore
from services.database_tables import metadata, push_deliveries, push_subscriptions


NOW = datetime(2026, 11, 14, 12, tzinfo=timezone.utc)


class Sender:
    def __init__(self):
        self.calls = []
        self.called = Event()

    def send_action(self, subscription):
        self.calls.append(subscription)
        self.called.set()
        return PushResult("accepted", 201)


@pytest.fixture
def store(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'test-push.db').as_posix()}")
    metadata.create_all(engine)
    # Synthetic capabilities only: the injected sender makes no network call.
    with engine.begin() as connection:
        for owner in ("owner-a", "owner-b"):
            connection.execute(push_subscriptions.insert().values(
                id=owner, owner=owner, endpoint=f"https://web.push.apple.com/{owner}",
                p256dh="synthetic-public", auth="synthetic-auth", active=True,
                created_at=NOW.isoformat(), updated_at=NOW.isoformat()))
    result = PushDeliveryStore(engine, owner="owner-a", sender=Sender(), enabled=True, now=lambda: NOW)
    yield result
    engine.dispose()


def runtime(store, tmp_path, **options):
    arguments = dict(store=store, owner_lock_path=tmp_path / "push.lock", scope="isolated_test",
                     previous_owner_stopped=True, enabled=True, poll_seconds=0.01,
                     max_backoff_seconds=0.04)
    arguments.update(options)
    return IsolatedPushRuntime(**arguments)


def enqueue(store, key="one"):
    item = ActivityStore(store.engine).record(
        event_key=key, kind="test", status="failed", severity="error",
        title="Test failure", summary="Review in Activity")
    assert store.enqueue(item["id"]) == 1


def rows(store):
    with store.engine.connect() as connection:
        return [dict(row) for row in connection.execute(select(push_deliveries)).mappings()]


def test_construction_and_default_off_do_not_recover_or_send(store, tmp_path):
    enqueue(store)
    with store.engine.begin() as connection:
        connection.execute(update(push_deliveries).values(state="sending", attempts=1))
    before = rows(store)
    worker = IsolatedPushRuntime(store=store, owner_lock_path=tmp_path / "push.lock",
                                 scope="isolated_test", previous_owner_stopped=True)
    assert rows(store) == before and not (tmp_path / "push.lock").exists()
    worker.start()
    worker.close()
    assert rows(store) == before and store.sender.calls == []
    assert worker.last_status == "disabled" and worker.recovered_deliveries == 0
    assert not (tmp_path / "push.lock").exists()


@pytest.mark.parametrize("options", [
    {"scope": "production"}, {"previous_owner_stopped": False}, {"previous_owner_stopped": 1},
    {"enabled": "1"}, {"poll_seconds": 0}, {"poll_seconds": True},
    {"poll_seconds": float("nan")}, {"poll_seconds": float("inf")}, {"poll_seconds": 61},
    {"max_backoff_seconds": 301}, {"max_backoff_seconds": 0.001}, {"shutdown_timeout": 0},
])
def test_configuration_fails_before_any_work(store, tmp_path, options):
    with pytest.raises(ValueError):
        runtime(store, tmp_path, **options)
    assert store.sender.calls == [] and not (tmp_path / "push.lock").exists()


def test_outbox_must_be_explicitly_enabled(store, tmp_path):
    store.enabled = False
    with pytest.raises(ValueError, match="Enable the injected"):
        runtime(store, tmp_path)


def test_background_send_persists_and_restart_never_repeats(store, tmp_path):
    enqueue(store)
    worker = runtime(store, tmp_path)
    worker.start()
    try:
        assert store.sender.called.wait(2)
        with pytest.raises(RuntimeError, match="already started"):
            worker.start()
    finally:
        worker.close()
    worker.close()
    assert rows(store)[0]["state"] == "accepted"
    second = runtime(store, tmp_path)
    second.start()
    second.close()
    assert len(store.sender.calls) == 1


def test_recovery_is_owner_scoped_and_unknown_is_never_resent(store, tmp_path):
    enqueue(store)
    other = PushDeliveryStore(store.engine, owner="owner-b", sender=store.sender, enabled=True)
    enqueue(other, "other")
    with store.engine.begin() as connection:
        connection.execute(update(push_deliveries).values(state="sending", attempts=1))
    worker = runtime(store, tmp_path)
    worker.start()
    worker.close()
    assert worker.recovered_deliveries == 1
    assert {row["owner"]: row["state"] for row in rows(store)} == {
        "owner-a": "unknown", "owner-b": "sending"}
    assert store.sender.calls == []


def test_live_owner_cannot_be_recovered_even_after_shutdown_timeout(store, tmp_path):
    enqueue(store)
    entered, release = Event(), Event()

    def blocked_send(subscription):
        store.sender.calls.append(subscription)
        entered.set()
        assert release.wait(3)
        return PushResult("accepted", 201)

    store.sender.send_action = blocked_send
    worker = runtime(store, tmp_path, shutdown_timeout=0.01)
    worker.start()
    try:
        assert entered.wait(2)
        with pytest.raises(RuntimeError, match="ownership retained"):
            worker.close()
        with pytest.raises(RuntimeError, match="Another InventoryIQ"):
            runtime(store, tmp_path).start()
        assert rows(store)[0]["state"] == "sending"
    finally:
        release.set()
        worker._shutdown_timeout = 2
        worker.close()
    second = runtime(store, tmp_path)
    second.start()
    second.close()
    assert second.recovered_deliveries == 0
    assert rows(store)[0]["state"] == "accepted" and len(store.sender.calls) == 1


def test_failure_to_save_acceptance_keeps_claim_until_confirmed_restart(store, tmp_path, caplog):
    enqueue(store)
    failed = Event()

    def reject_result_write(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE push_deliveries") and "accepted" in parameters:
            failed.set()
            raise RuntimeError("PRIVATE_PROVIDER_BODY")

    sqlalchemy_event.listen(store.engine, "before_cursor_execute", reject_result_write)
    worker = runtime(store, tmp_path)
    try:
        worker.start()
        assert failed.wait(2)
        worker.close()
    finally:
        worker.close()
        sqlalchemy_event.remove(store.engine, "before_cursor_execute", reject_result_write)
    assert rows(store)[0]["state"] == "sending"
    assert "PRIVATE_PROVIDER_BODY" not in caplog.text
    second = runtime(store, tmp_path)
    second.start()
    second.close()
    assert second.recovered_deliveries == 1 and rows(store)[0]["state"] == "unknown"
    assert len(store.sender.calls) == 1


def test_failed_start_releases_lock_without_dispatch(store, tmp_path, monkeypatch):
    original = store.mark_interrupted_unknown

    def fail_recovery(**kwargs):
        raise RuntimeError("Test database unavailable")

    monkeypatch.setattr(store, "mark_interrupted_unknown", fail_recovery)
    with pytest.raises(RuntimeError, match="unavailable"):
        runtime(store, tmp_path).start()
    monkeypatch.setattr(store, "mark_interrupted_unknown", original)
    worker = runtime(store, tmp_path)
    worker.start()
    worker.close()
    assert store.sender.calls == []


def test_idle_and_store_errors_back_off_with_a_cap_and_success_resets(store, tmp_path, monkeypatch, caplog):
    outcomes = iter(["idle", OSError("PRIVATE_BODY"), "idle", "idle", "accepted", "idle"])

    def dispatch():
        value = next(outcomes)
        if isinstance(value, Exception):
            raise value
        return value

    class ControlledStop:
        delays = []

        def is_set(self):
            return False

        def wait(self, delay):
            self.delays.append(delay)
            return len(self.delays) == 6

    monkeypatch.setattr(store, "dispatch_one", dispatch)
    worker = runtime(store, tmp_path)
    worker._stop = ControlledStop()
    worker._run()
    assert worker._stop.delays == [0.01, 0.02, 0.04, 0.04, 0.01, 0.01]
    assert "PRIVATE_BODY" not in caplog.text


def test_idle_wait_is_interrupted_by_shutdown(store, tmp_path, monkeypatch):
    entered = Event()

    def idle():
        entered.set()
        return "idle"

    monkeypatch.setattr(store, "dispatch_one", idle)
    worker = runtime(store, tmp_path, poll_seconds=60, max_backoff_seconds=60, shutdown_timeout=0.1)
    worker.start()
    assert entered.wait(2)
    worker.close()  # Would time out if polling used an uninterruptible sleep.
