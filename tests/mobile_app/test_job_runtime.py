from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys
import threading

import pytest
from sqlalchemy import create_engine, select

from mobile_app.job_runtime import IsolatedJobRuntime, _SchedulerOwner
from mobile_app.job_scheduler import JOB_NAMES, JobResult
from services.app_job_runs import JobRunStore
from services.database_tables import activity_events, metadata


NOW = datetime(2026, 11, 14, 12, 1, tzinfo=timezone.utc)
SLOT = "stockx_orders:2026-11-14T12:00:00+00:00"


@pytest.fixture
def store(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'isolated-jobs.db').as_posix()}")
    metadata.create_all(engine)
    try:
        yield JobRunStore(engine)
    finally:
        engine.dispose()


def runtime(store, path, action=lambda name: None, **options):
    return IsolatedJobRuntime(
        {name: (lambda name=name: action(name) or JobResult("succeeded", "Test job completed."))
         for name in JOB_NAMES}, store=store, owner_lock_path=path,
        scope="isolated_test", previous_owner_stopped=True, clock=lambda: NOW,
        poll_seconds=0.01, **options,
    )


def test_scope_and_stopped_owner_are_required_before_any_work(store, tmp_path):
    calls = []
    callbacks = {name: lambda: calls.append("ran") for name in JOB_NAMES}
    for scope, stopped in (("production", True), ("isolated_test", False), ("isolated_test", 1)):
        with pytest.raises(ValueError):
            IsolatedJobRuntime(callbacks, store=store, owner_lock_path=tmp_path / "owner.lock",
                               scope=scope, previous_owner_stopped=stopped)
    assert calls == []
    assert not (tmp_path / "owner.lock").exists()


def test_crashed_claim_is_reported_without_replay_and_new_owner_cannot_repeat(store, tmp_path):
    assert store.claim_slot(SLOT)
    calls = []
    first = runtime(store, tmp_path / "owner.lock", calls.append)
    assert first.recovered_slots == ()
    assert store.unresolved()  # Construction does not recover or start work.
    first.start()
    first.close()
    first.close()
    assert first.recovered_slots == (SLOT,)
    assert calls == []
    second = runtime(store, tmp_path / "owner.lock", calls.append)
    second.start()
    second.close()
    assert second.recovered_slots == ()
    assert calls == []
    with store.engine.connect() as connection:
        event = connection.execute(select(activity_events)).mappings().one()
    assert event["status"] == "needs_review"
    assert event["event_key"] == f"job:{SLOT}"


def test_completed_fake_job_persists_before_shutdown_and_is_not_repeated(store, tmp_path):
    called = threading.Event()
    calls = []

    def action(name):
        calls.append(name)
        called.set()

    first = runtime(store, tmp_path / "owner.lock", action)
    first.start()
    try:
        assert called.wait(2)
        with pytest.raises(RuntimeError, match="already started"):
            first.start()
    finally:
        first.close()
    second = runtime(store, tmp_path / "owner.lock", action)
    second.start()
    second.close()
    assert calls == ["stockx_orders"]
    assert store.unresolved() == []
    with store.engine.connect() as connection:
        assert connection.execute(select(activity_events)).mappings().one()["status"] == "succeeded"


def test_second_owner_cannot_recover_active_claim(store, tmp_path):
    entered, release = threading.Event(), threading.Event()

    def action(name):
        entered.set()
        assert release.wait(2)

    first = runtime(store, tmp_path / "owner.lock", action)
    second = runtime(store, tmp_path / "owner.lock")
    first.start()
    try:
        assert entered.wait(2)
        with pytest.raises(RuntimeError, match="Another InventoryIQ"):
            second.start()
        assert [row["slot_id"] for row in store.unresolved()] == [SLOT]
    finally:
        release.set()
        first.close()
    assert store.unresolved() == []


def test_shutdown_retries_failed_outcome_sink_without_replaying_callback(store, tmp_path, monkeypatch):
    attempted = threading.Event()
    original = store.finish
    outcomes, calls = [], []

    def finish(outcome):
        outcomes.append(outcome)
        if len(outcomes) == 1:
            attempted.set()
            raise OSError("private provider response")
        original(outcome)

    monkeypatch.setattr(store, "finish", finish)
    jobs = runtime(store, tmp_path / "owner.lock", calls.append)
    jobs.start()
    assert attempted.wait(2)
    jobs.close()
    assert calls == ["stockx_orders"]
    assert len(outcomes) == 2 and outcomes[0] is outcomes[1]
    assert store.unresolved() == []


def test_stop_timeout_keeps_ownership_until_successful_retry(store, tmp_path, monkeypatch):
    jobs = runtime(store, tmp_path / "owner.lock")
    jobs.start()
    stop = jobs._scheduler.stop

    def fail_stop():
        raise RuntimeError("Scheduler did not stop before timeout.")

    monkeypatch.setattr(jobs._scheduler, "stop", fail_stop)
    try:
        with pytest.raises(RuntimeError, match="timeout"):
            jobs.close()
        with pytest.raises(RuntimeError, match="Another InventoryIQ"):
            runtime(store, tmp_path / "owner.lock").start()
    finally:
        monkeypatch.setattr(jobs._scheduler, "stop", stop)
        jobs.close()


def test_recovery_failure_releases_ownership_without_starting_callbacks(store, tmp_path, monkeypatch):
    calls = []
    jobs = runtime(store, tmp_path / "owner.lock", calls.append)

    def fail_recovery(**kwargs):
        raise OSError("store unavailable")

    monkeypatch.setattr(store, "mark_unresolved_for_review", fail_recovery)
    with pytest.raises(OSError, match="unavailable"):
        jobs.start()
    owner = _SchedulerOwner(tmp_path / "owner.lock")
    owner.acquire()
    owner.close()
    assert calls == []


def test_os_ownership_blocks_other_process_and_crash_releases_without_deleting_file(tmp_path):
    script = tmp_path / "lock_worker.py"
    script.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path.cwd()))\n"
        "from mobile_app.job_runtime import _SchedulerOwner\n"
        "owner = _SchedulerOwner(sys.argv[1])\n"
        "owner.acquire()\n"
        "# Exit without close, as with process failure.\n",
        encoding="utf-8",
    )
    path = tmp_path / "owner.lock"
    owner = _SchedulerOwner(path)
    owner.acquire()
    args = [sys.executable, str(script), str(path)]
    project = Path(__file__).resolve().parents[2]
    try:
        result = subprocess.run(args, cwd=project, capture_output=True, text=True, timeout=10)
        assert result.returncode != 0
        assert "Another InventoryIQ" in result.stderr
    finally:
        owner.close()
    result = subprocess.run(args, cwd=project, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert path.exists()
    owner.acquire()
    owner.close()
