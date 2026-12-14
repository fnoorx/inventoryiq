"""Prepared job ownership is exercised only against local PostgreSQL and fakes."""

from datetime import datetime, timedelta, timezone
import os
import threading

import pytest
from sqlalchemy import create_engine

from mobile_app.job_scheduler import JOB_NAMES, JobResult
from mobile_app.production_job_runtime import PostgresJobOwner, PreparedProductionJobRuntime
from services.app_job_runs import JobRunStore


NOW = datetime(2026, 11, 14, 12, 1, tzinfo=timezone.utc)
SLOT = "stockx_orders:2026-11-14T12:01:00.000+00:00"
OLD_SLOT = "inventory_daily:2026-11-13"
POSTGRES_URL = os.getenv("TEST_POSTGRES_DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(not POSTGRES_URL, reason="local TEST_POSTGRES_DATABASE_URL is not configured")


@pytest.fixture
def engine():
    value = create_engine(POSTGRES_URL)
    try:
        yield value
    finally:
        value.dispose()


class FakeStore(JobRunStore):
    """Keep runtime tests away from even local business tables."""

    def __init__(self, engine):
        super().__init__(engine)
        self.started = {OLD_SLOT}
        self.finished = {}
        self.recovery_calls = 0
        self.order_claimed_at = None

    def claim_slot(self, slot_id):
        if slot_id in self.started or slot_id in self.finished:
            return False
        self.started.add(slot_id)
        if slot_id.startswith("stockx_orders:"):
            self.order_claimed_at = NOW
        return True

    def last_claimed_at(self, job_name):
        assert job_name == "stockx_orders"
        return self.order_claimed_at

    def finish(self, outcome):
        self.started.remove(outcome.slot_id)
        self.finished[outcome.slot_id] = outcome

    def mark_unresolved_for_review(self, *, owner_stopped):
        assert owner_stopped is True
        self.recovery_calls += 1
        old = tuple(sorted(self.started))
        for slot in old:
            self.started.remove(slot)
            self.finished[slot] = "needs_review"
        return old


def callbacks(action):
    return {name: (lambda name=name: action(name) or JobResult("succeeded", "Fake job completed."))
            for name in JOB_NAMES}


def runtime(engine, store, action=lambda name: None, **options):
    return PreparedProductionJobRuntime(
        callbacks(action), engine=engine, store=store,
        scope="production_prepared", enabled=True, previous_owner_stopped=True,
        enabled_jobs={"stockx_orders"}, initial_order_poll_at=NOW - timedelta(hours=3),
        clock=lambda: NOW, poll_seconds=0.01, **options,
    )


def test_postgres_advisory_owner_blocks_second_session_until_release(engine):
    first, second = PostgresJobOwner(engine), PostgresJobOwner(engine)
    first.acquire()
    try:
        first.verify()
        with pytest.raises(RuntimeError, match="Another InventoryIQ"):
            second.acquire()
        first.verify()
    finally:
        first.close()
    second.acquire()
    second.close()


def test_default_off_and_stopped_owner_assertion_prevent_work(engine):
    store, calls = FakeStore(engine), []
    inactive = PreparedProductionJobRuntime(callbacks(calls.append), engine=engine, store=store,
        scope="production_prepared")
    with pytest.raises(RuntimeError, match="disabled"):
        inactive.start()
    for stopped, enabled_jobs in ((False, {"stockx_orders"}), (True, None)):
        with pytest.raises(ValueError):
            PreparedProductionJobRuntime(callbacks(calls.append), engine=engine, store=store,
                scope="production_prepared", enabled=True,
                previous_owner_stopped=stopped, enabled_jobs=enabled_jobs)
    assert store.recovery_calls == 0 and calls == []


def test_schema_mismatch_releases_lock_without_running_callback(engine, monkeypatch):
    monkeypatch.setattr("mobile_app.production_job_runtime.EXPECTED_REVISION", "unreviewed-revision")
    store, calls = FakeStore(engine), []
    owner = runtime(engine, store, calls.append)
    with pytest.raises(RuntimeError, match="reviewed revision"):
        owner.start()
    assert store.recovery_calls == 0 and calls == []
    free = PostgresJobOwner(engine)
    free.acquire()
    free.close()


def test_recovery_is_review_only_and_one_fake_job_runs_once(engine):
    store, calls = FakeStore(engine), []
    done = threading.Event()

    def action(name):
        calls.append(name)
        done.set()

    first = runtime(engine, store, action)
    assert store.started == {OLD_SLOT}
    first.start()
    try:
        assert done.wait(2)
    finally:
        first.close()
    assert first.recovered_slots == (OLD_SLOT,)
    assert store.finished[OLD_SLOT] == "needs_review"
    assert store.finished[SLOT].status == "succeeded"
    assert calls == ["stockx_orders"]
    second = runtime(engine, store, action)
    second.start()
    second.close()
    assert second.recovered_slots == ()
    assert calls == ["stockx_orders"]


def test_order_poll_waits_since_last_saved_claim_after_restart(engine):
    store, calls = FakeStore(engine), []
    store.order_claimed_at = NOW - timedelta(hours=2)
    owner = runtime(engine, store, calls.append)
    owner.start()
    try:
        assert owner._scheduler.tick(NOW) == ()
    finally:
        owner.close()
    assert calls == []


def test_order_poll_waits_since_newer_legacy_poll_after_rollback(engine):
    store, calls = FakeStore(engine), []
    store.order_claimed_at = NOW - timedelta(hours=6)
    owner = PreparedProductionJobRuntime(
        callbacks(calls.append), engine=engine, store=store,
        scope="production_prepared", enabled=True, previous_owner_stopped=True,
        enabled_jobs={"stockx_orders"}, initial_order_poll_at=NOW - timedelta(hours=1),
        clock=lambda: NOW, poll_seconds=0.01,
    )
    owner.start()
    try:
        assert owner._scheduler.tick(NOW) == ()
    finally:
        owner.close()
    assert calls == []


def test_first_order_poll_requires_reviewed_legacy_timestamp(engine):
    store, calls = FakeStore(engine), []
    owner = PreparedProductionJobRuntime(
        callbacks(calls.append), engine=engine, store=store,
        scope="production_prepared", enabled=True, previous_owner_stopped=True,
        enabled_jobs={"stockx_orders"}, clock=lambda: NOW, poll_seconds=0.01,
    )
    with pytest.raises(RuntimeError, match="last legacy order poll"):
        owner.start()
    assert calls == [] and store.recovery_calls == 0
    free = PostgresJobOwner(engine)
    free.acquire()
    free.close()


def test_second_runtime_cannot_recover_while_first_callback_is_active(engine):
    store = FakeStore(engine)
    entered, release = threading.Event(), threading.Event()

    def action(_name):
        entered.set()
        assert release.wait(2)

    first, second = runtime(engine, store, action), runtime(engine, store)
    first.start()
    try:
        assert entered.wait(2)
        with pytest.raises(RuntimeError, match="Another InventoryIQ"):
            second.start()
        assert store.recovery_calls == 1
        assert SLOT in store.started
    finally:
        release.set()
        first.close()


def test_stop_timeout_keeps_advisory_lock_until_a_later_close(engine, monkeypatch):
    store = FakeStore(engine)
    first, second = runtime(engine, store), runtime(engine, store)
    first.start()
    stop = first._scheduler.stop
    monkeypatch.setattr(first._scheduler, "stop", lambda: (_ for _ in ()).throw(RuntimeError("timeout")))
    try:
        with pytest.raises(RuntimeError, match="timeout"):
            first.close()
        with pytest.raises(RuntimeError, match="Another InventoryIQ"):
            second.start()
    finally:
        monkeypatch.setattr(first._scheduler, "stop", stop)
        first.close()
