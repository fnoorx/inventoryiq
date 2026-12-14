"""The prepared push owner is exercised with local PostgreSQL and a fake sender."""

import os
import threading

import pytest
from sqlalchemy import create_engine

from mobile_app.production_job_runtime import PostgresJobOwner
from mobile_app.production_push_runtime import PUSH_LOCK_ID, PreparedProductionPushRuntime
from mobile_app.push_delivery import PushDeliveryStore


POSTGRES_URL = os.getenv("TEST_POSTGRES_DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(not POSTGRES_URL, reason="local TEST_POSTGRES_DATABASE_URL is not configured")


@pytest.fixture
def engine():
    value = create_engine(POSTGRES_URL)
    try:
        yield value
    finally:
        value.dispose()


class FakeOutbox(PushDeliveryStore):
    def __init__(self, engine, *, on_dispatch=lambda: None):
        sender = type("FakeSender", (), {"send_action": lambda self, subscription: None})()
        super().__init__(engine, owner="test-owner", sender=sender, enabled=True)
        self.on_dispatch = on_dispatch
        self.dispatches = self.recoveries = 0

    def mark_interrupted_unknown(self, *, dispatcher_stopped):
        assert dispatcher_stopped is True
        self.recoveries += 1
        return 2

    def dispatch_one(self):
        self.dispatches += 1
        self.on_dispatch()
        return "idle"


def runtime(engine, outbox, **options):
    return PreparedProductionPushRuntime(
        engine=engine, store=outbox, scope="production_prepared",
        previous_dispatcher_stopped=True, enabled=True,
        poll_seconds=0.01, max_backoff_seconds=0.05,
        **options,
    )


def test_default_off_requires_explicit_owner_and_sends_nothing(engine):
    outbox = FakeOutbox(engine)
    disabled = PreparedProductionPushRuntime(engine=engine, store=outbox, scope="production_prepared")
    with pytest.raises(RuntimeError, match="disabled"):
        disabled.start()
    with pytest.raises(ValueError, match="former push dispatcher"):
        PreparedProductionPushRuntime(engine=engine, store=outbox,
            scope="production_prepared", enabled=True)
    outbox.sender = object()
    with pytest.raises(ValueError, match="explicit push sender"):
        runtime(engine, outbox)
    assert outbox.dispatches == outbox.recoveries == 0


def test_push_lock_is_distinct_from_business_job_lock(engine):
    outbox = FakeOutbox(engine)
    push = runtime(engine, outbox)
    jobs = PostgresJobOwner(engine)
    push.start()
    try:
        jobs.acquire()
        jobs.verify()
        competing_push = PostgresJobOwner(engine, lock_id=PUSH_LOCK_ID)
        with pytest.raises(RuntimeError, match="Another InventoryIQ"):
            competing_push.acquire()
    finally:
        jobs.close()
        push.close()
    assert outbox.recoveries == 1 and outbox.dispatches >= 1


def test_schema_mismatch_releases_push_owner_before_dispatch(engine, monkeypatch):
    monkeypatch.setattr("mobile_app.production_push_runtime.EXPECTED_REVISION", "not-reviewed")
    outbox = FakeOutbox(engine)
    push = runtime(engine, outbox)
    with pytest.raises(RuntimeError, match="reviewed revision"):
        push.start()
    assert outbox.recoveries == outbox.dispatches == 0
    free = PostgresJobOwner(engine, lock_id=PUSH_LOCK_ID)
    free.acquire()
    free.close()


def test_active_dispatch_and_stop_timeout_retain_ownership(engine):
    entered, release = threading.Event(), threading.Event()

    def block():
        entered.set()
        assert release.wait(5)

    outbox = FakeOutbox(engine, on_dispatch=block)
    push = runtime(engine, outbox, shutdown_timeout=0.01)
    push.start()
    assert entered.wait(2)
    try:
        with pytest.raises(RuntimeError, match="timeout"):
            push.close()
        competing = PostgresJobOwner(engine, lock_id=PUSH_LOCK_ID)
        with pytest.raises(RuntimeError, match="Another InventoryIQ"):
            competing.acquire()
    finally:
        release.set()
        push.close()
