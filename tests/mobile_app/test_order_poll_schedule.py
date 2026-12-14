"""Chosen 180-minute process-relative order cadence and restart spacing."""

from datetime import datetime, timedelta, timezone

import pytest

from mobile_app.job_scheduler import JOB_NAMES, JobResult, JobScheduler, due_slots
from mobile_app.order_poll_schedule import relative_order_slot


UTC = timezone.utc
NOW = datetime(2026, 11, 14, 12, 17, 9, 123000, tzinfo=UTC)


def test_initial_poll_is_due_and_next_poll_waits_three_hours_from_saved_claim():
    initial = relative_order_slot(NOW, None)
    assert initial.slot_id == "stockx_orders:2026-11-14T12:17:09.123+00:00"
    assert relative_order_slot(NOW + timedelta(hours=2, minutes=59), NOW) is None
    next_poll = relative_order_slot(NOW + timedelta(hours=3), NOW)
    assert next_poll.due_at == NOW + timedelta(hours=3)
    assert next_poll.slot_id == "stockx_orders:2026-11-14T15:17:09.123+00:00"


def test_restart_after_long_gap_gets_one_due_poll_without_backlog():
    last = NOW - timedelta(hours=10)
    slot = relative_order_slot(NOW, last)
    assert slot is not None
    assert slot.due_at == last + timedelta(hours=3)
    assert relative_order_slot(NOW + timedelta(seconds=1), NOW) is None


def test_relative_poll_rejects_naive_times():
    with pytest.raises(ValueError, match="timezone-aware"):
        relative_order_slot(NOW.replace(tzinfo=None), None)
    with pytest.raises(ValueError, match="timezone-aware"):
        relative_order_slot(NOW, NOW.replace(tzinfo=None))


def test_scheduler_accepts_reviewed_slot_provider_without_fixed_utc_order_slot():
    calls, claimed = [], []
    def provider(now, *, max_start_lag):
        daily = [slot for slot in due_slots(now, max_start_lag=max_start_lag)
                 if slot.job_name != "stockx_orders"]
        order = relative_order_slot(now, NOW - timedelta(hours=3))
        return tuple(daily + [order]) if order else tuple(daily)

    callbacks = {name: (lambda name=name: calls.append(name) or JobResult("succeeded"))
                 for name in JOB_NAMES}
    scheduler = JobScheduler(
        callbacks, claim_slot=lambda slot: claimed.append(slot) or True,
        outcome_sink=lambda result: None, clock=lambda: NOW,
        enabled_jobs={"stockx_orders"}, slot_provider=provider,
    )
    scheduler.tick()
    assert calls == ["stockx_orders"]
    assert claimed == ["stockx_orders:2026-11-14T12:17:09.123+00:00"]
