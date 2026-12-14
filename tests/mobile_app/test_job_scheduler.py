from datetime import datetime, timedelta, timezone
import threading

import pytest

from mobile_app.job_scheduler import JOB_NAMES, JobResult, JobScheduler, due_slots


UTC = timezone.utc


def callbacks(action=lambda name: None):
    return {name: (lambda name=name: action(name) or JobResult("succeeded")) for name in JOB_NAMES}


def test_toronto_daily_slots_follow_dst_and_preserve_local_time():
    winter = due_slots(datetime(2026, 11, 14, 13, 30, tzinfo=UTC))
    summer = due_slots(datetime(2026, 7, 14, 12, 30, tzinfo=UTC))
    assert [slot.slot_id for slot in winter] == ["inventory_daily:2026-11-14"]
    assert [slot.slot_id for slot in summer] == ["inventory_daily:2026-07-14"]
    assert [slot.slot_id for slot in due_slots(datetime(2026, 11, 14, 14, tzinfo=UTC))] == [
        "repricer_morning:2026-11-14"
    ]
    assert [slot.slot_id for slot in due_slots(datetime(2026, 11, 15, 2, tzinfo=UTC))] == [
        "repricer_evening:2026-11-14"
    ]


def test_order_poll_uses_three_hour_utc_slots_and_skips_stale_runs():
    first = due_slots(datetime(2026, 11, 14, 12, 1, tzinfo=UTC))
    assert [slot.slot_id for slot in first] == ["stockx_orders:2026-11-14T12:00:00+00:00"]
    assert due_slots(datetime(2026, 11, 14, 12, 5, tzinfo=UTC)) == ()
    assert due_slots(datetime(2026, 11, 14, 14, 59, tzinfo=UTC)) == ()
    second = due_slots(datetime(2026, 11, 14, 15, tzinfo=UTC))
    assert [slot.slot_id for slot in second] == ["stockx_orders:2026-11-14T15:00:00+00:00"]


def test_tick_claims_once_and_reports_safe_failure_without_exception_text():
    now = datetime(2026, 11, 14, 12, 1, tzinfo=UTC)
    claimed, outcomes, calls = set(), [], []

    def claim(slot_id):
        if slot_id in claimed:
            return False
        claimed.add(slot_id)
        return True

    def action(name):
        calls.append(name)
        raise RuntimeError("provider secret must not appear in the activity record")

    scheduler = JobScheduler(callbacks(action), claim_slot=claim,
                             outcome_sink=outcomes.append, clock=lambda: now)
    assert outcomes == []  # Construction cannot start a job.
    assert len(scheduler.tick()) == 1
    assert scheduler.tick() == ()
    assert calls == ["stockx_orders"]
    assert outcomes[0].status == "failed"
    assert outcomes[0].error_type == "RuntimeError"
    assert "provider secret" not in repr(outcomes[0])
    assert outcomes[0].started_at == now == outcomes[0].finished_at


def test_local_slot_guard_prevents_repeat_even_if_claim_adapter_is_permissive():
    now = datetime(2026, 11, 14, 12, 1, tzinfo=UTC)
    calls = []
    scheduler = JobScheduler(callbacks(calls.append), claim_slot=lambda slot_id: True,
                             outcome_sink=lambda outcome: None, clock=lambda: now)
    assert len(scheduler.tick()) == 1
    assert scheduler.tick() == ()
    assert calls == ["stockx_orders"]


def test_adapter_classifies_non_exception_failure_without_faking_success():
    now = datetime(2026, 11, 14, 12, 1, tzinfo=UTC)
    outcomes = []
    scheduler = JobScheduler(callbacks(lambda name: JobResult("needs_review")),
                             claim_slot=lambda slot_id: True,
                             outcome_sink=outcomes.append, clock=lambda: now)
    scheduler.tick()
    assert outcomes[0].status == "needs_review"
    assert outcomes[0].error_type is None


def test_adapter_summary_is_copied_and_bounded():
    now = datetime(2026, 11, 14, 12, 1, tzinfo=UTC)
    recorded = []
    scheduler = JobScheduler(
        callbacks(lambda name: JobResult("needs_review", "Two orders need review", "Matched 7; held 2")),
        claim_slot=lambda slot_id: True, outcome_sink=recorded.append, clock=lambda: now)
    scheduler.tick()
    assert (recorded[0].summary, recorded[0].detail) == ("Two orders need review", "Matched 7; held 2")

    with pytest.raises(ValueError, match="bounded nonempty"):
        JobResult("succeeded", summary="x" * 241)
    with pytest.raises(ValueError, match="bounded nonempty"):
        JobResult("succeeded", detail="x" * 2001)


def test_failed_outcome_sink_retries_same_result_without_rerunning_job():
    due = datetime(2026, 11, 14, 12, 1, tzinfo=UTC)
    later = datetime(2026, 11, 14, 12, 10, tzinfo=UTC)
    calls, attempted, recorded = [], [], []

    def sink(outcome):
        attempted.append(outcome)
        if len(attempted) == 1:
            raise OSError("temporary storage failure")
        recorded.append(outcome)

    scheduler = JobScheduler(callbacks(calls.append), claim_slot=lambda slot_id: True,
                             outcome_sink=sink, clock=lambda: due)
    with pytest.raises(OSError, match="temporary storage failure"):
        scheduler.tick()
    assert calls == ["stockx_orders"]
    assert recorded == []
    assert scheduler.tick(later) == (attempted[0],)
    assert len(attempted) == 2 and attempted[0] is attempted[1]
    assert recorded == [attempted[0]]
    assert calls == ["stockx_orders"]


def test_concurrent_ticks_never_run_the_same_or_another_job_in_parallel():
    now = datetime(2026, 11, 14, 15, tzinfo=UTC)
    entered, release = threading.Event(), threading.Event()
    calls = []

    def action(name):
        calls.append(name)
        entered.set()
        assert release.wait(2)

    scheduler = JobScheduler(callbacks(action), claim_slot=lambda slot_id: True,
                             outcome_sink=lambda outcome: None, clock=lambda: now)
    thread = threading.Thread(target=scheduler.tick)
    thread.start()
    assert entered.wait(2)
    assert scheduler.tick() == ()
    release.set()
    thread.join(2)
    assert not thread.is_alive()
    assert calls == ["stockx_orders"]


def test_explicit_start_and_stop_have_no_business_service_dependency():
    now = datetime(2026, 11, 14, 12, 1, tzinfo=UTC)
    called = threading.Event()
    scheduler = JobScheduler(callbacks(lambda name: called.set()), claim_slot=lambda slot_id: True,
                             outcome_sink=lambda outcome: None, clock=lambda: now,
                             poll_seconds=0.01)
    assert not called.is_set()
    scheduler.start()
    try:
        assert called.wait(2)
        with pytest.raises(RuntimeError, match="already started"):
            scheduler.start()
    finally:
        scheduler.stop()


def test_invalid_clock_and_start_lag_are_rejected():
    with pytest.raises(ValueError, match="timezone-aware"):
        due_slots(datetime(2026, 11, 14, 12, 0))
    with pytest.raises(ValueError, match="Start lag"):
        due_slots(datetime(2026, 11, 14, 12, 0, tzinfo=UTC), max_start_lag=timedelta(hours=3))


def test_disabled_job_is_neither_claimed_nor_run():
    now = datetime(2026, 11, 14, 12, 1, tzinfo=UTC)
    claimed, called = [], []
    scheduler = JobScheduler(callbacks(called.append), claim_slot=lambda slot: claimed.append(slot) or True,
                             outcome_sink=lambda outcome: None, clock=lambda: now,
                             enabled_jobs={"inventory_daily", "repricer_morning", "repricer_evening"})
    assert scheduler.tick() == ()
    assert claimed == called == []

    with pytest.raises(ValueError, match="Enabled jobs"):
        JobScheduler(callbacks(), claim_slot=lambda slot: True, outcome_sink=lambda outcome: None,
                     enabled_jobs={"unknown"})


def _toronto(hour, minute=0, day=17):
    from mobile_app.job_scheduler import TORONTO
    return datetime(2026, 11, day, hour, minute, tzinfo=TORONTO)


def test_daily_jobs_run_late_within_their_catch_up_window():
    from mobile_app.job_scheduler import catch_up_daily_slots
    never = lambda name: None
    # 10:40: daily sync and the morning repricer are late but still due.
    names = {slot.job_name for slot in catch_up_daily_slots(_toronto(10, 40), last_claimed=never)}
    assert names == {"inventory_daily", "activity_digest", "repricer_morning"}
    assert not catch_up_daily_slots(_toronto(8, 29), last_claimed=never)
    late = catch_up_daily_slots(_toronto(22, 59), last_claimed=never)
    assert [slot.job_name for slot in late] == ["repricer_evening"] and not late[0].missed
    assert not catch_up_daily_slots(_toronto(23, 1), last_claimed=never)


def test_missed_slots_are_reported_only_after_the_app_ran_that_job():
    from mobile_app.job_scheduler import catch_up_daily_slots
    yesterday = _toronto(9, 1, day=16)
    slots = catch_up_daily_slots(_toronto(12, 15), last_claimed=lambda name: yesterday)
    missed = {slot.job_name for slot in slots if slot.missed}
    assert missed == {"repricer_morning"}  # its window ended at 12:00; daily sync's runs to 12:30
    ran_today = catch_up_daily_slots(_toronto(12, 30), last_claimed=lambda name: _toronto(9, 2))
    assert not any(slot.missed for slot in ran_today)


def test_missed_slot_is_recorded_once_and_never_run():
    from mobile_app.job_scheduler import catch_up_daily_slots
    ran, outcomes, claimed = [], [], set()

    def claim(slot_id):
        if slot_id in claimed:
            return False
        claimed.add(slot_id)
        return True

    callbacks = {name: (lambda name=name: ran.append(name) or JobResult("succeeded")) for name in JOB_NAMES}
    yesterday = _toronto(21, 1, day=16)
    scheduler = JobScheduler(callbacks, claim_slot=claim, outcome_sink=outcomes.append,
                             enabled_jobs={"repricer_morning"},
                             slot_provider=lambda now, **_: catch_up_daily_slots(now, last_claimed=lambda n: yesterday))
    scheduler.tick(_toronto(13))
    scheduler.tick(_toronto(13, 5))
    assert ran == [] and len(outcomes) == 1
    assert outcomes[0].status == "needs_review" and outcomes[0].summary.startswith("Missed 09:00")
