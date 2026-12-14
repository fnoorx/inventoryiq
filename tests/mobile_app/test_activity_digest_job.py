"""The daily Activity digest is a fifth, quiet, once-per-Toronto-day scheduled job."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, select

from mobile_app.activity_digest import record_daily_digest
from mobile_app.job_adapters import activity_digest_result, isolated_job_callbacks
from mobile_app.job_scheduler import DAILY_TIMES, JOB_NAMES, JobResult, JobScheduler, due_slots
from mobile_app.production_job_callbacks import BusinessJobServices, prepared_business_callbacks
from services.app_job_runs import JobRunStore
from services.database_tables import activity_events, metadata, push_deliveries
from tests.mobile_app.test_activity_attention import stored_event

UTC = timezone.utc


def test_digest_is_scheduled_daily_at_0845_toronto_in_every_season():
    assert "activity_digest" in JOB_NAMES and DAILY_TIMES["activity_digest"] == (8, 45)
    winter = due_slots(datetime(2026, 11, 14, 13, 45, tzinfo=UTC))
    summer = due_slots(datetime(2026, 7, 14, 12, 45, tzinfo=UTC))
    assert [s.slot_id for s in winter] == ["activity_digest:2026-11-14"]
    assert [s.slot_id for s in summer] == ["activity_digest:2026-07-14"]
    with pytest.raises(ValueError, match="five"):
        JobScheduler({name: (lambda: JobResult("succeeded")) for name in JOB_NAMES[:4]},
                     claim_slot=lambda s: True, outcome_sink=lambda o: None)


def test_adapter_summaries_are_counts_only():
    assert activity_digest_result({"digest_date": "2026-11-15", "event_id": None,
                                   "recorded": False, "queued": 0}).status == "skipped"
    done = activity_digest_result({"digest_date": "2026-11-15", "event_id": 4, "recorded": True, "queued": 1})
    assert done.status == "succeeded" and "recorded" in done.summary and "1 device" in done.summary
    assert activity_digest_result("garbage").status == "needs_review"


def services():
    return BusinessJobServices(lambda: None, lambda: None, lambda: None, lambda *a, **k: None)


def test_prepared_plan_only_offers_digest_when_a_recorder_is_supplied():
    plain = prepared_business_callbacks(services=services(), environment={})
    assert set(plain.callbacks) == set(JOB_NAMES)
    off = prepared_business_callbacks(services=services(), environment={}, enabled=True,
                                      previous_owner_stopped=True, order_poll_policy_reviewed=True)
    assert "activity_digest" not in off.enabled_jobs
    with pytest.raises(ValueError):
        prepared_business_callbacks(services=services(), environment={}, enabled=True,
                                    previous_owner_stopped=True, order_poll_policy_reviewed=True,
                                    requested_jobs=frozenset({"activity_digest"}))
    calls = []
    plan = prepared_business_callbacks(
        services=services(), environment={}, enabled=True, previous_owner_stopped=True, order_poll_policy_reviewed=True,
        requested_jobs=frozenset({"activity_digest"}),
        activity_digest=lambda: calls.append("x") or {"digest_date": "2026-11-15", "event_id": 1,
                                                       "recorded": True, "queued": 0})
    assert plan.enabled_jobs == frozenset({"activity_digest"})
    assert plan.callbacks["activity_digest"]().status == "succeeded" and calls == ["x"]
    with pytest.raises(RuntimeError, match="disabled"):
        plan.callbacks["inventory_daily"]()


def test_a_failing_recorder_gives_a_safe_failed_result():
    def boom():
        raise RuntimeError("secret detail")

    plan = prepared_business_callbacks(services=services(), environment={}, enabled=True,
                                       previous_owner_stopped=True, order_poll_policy_reviewed=True, activity_digest=boom)
    result = plan.callbacks["activity_digest"]()
    assert result.status == "failed" and "secret" not in result.summary


def test_isolated_callbacks_include_digest_and_skip_without_one():
    jobs = isolated_job_callbacks(scope="isolated_test", daily_sync=lambda: None,
                                  order_sync=lambda: None, shadow_repricer=lambda *a, **k: None)
    assert set(jobs) == set(JOB_NAMES) and jobs["activity_digest"]().status == "skipped"


def test_scheduled_digest_runs_once_per_day_and_its_own_event_is_quiet(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'digest.db').as_posix()}")
    metadata.create_all(engine)
    try:
        stored_event(engine, "a", "2026-11-13T15:00:00.000+00:00")
        pushed = []
        store = JobRunStore(engine, enqueue_routine=lambda c, event_id: pushed.append(event_id))
        now = datetime(2026, 11, 14, 13, 45, tzinfo=UTC)
        calls = []

        def digest():
            calls.append(1)
            return activity_digest_result(record_daily_digest(engine, owner="owner-a", now=now))

        jobs = {name: (lambda: JobResult("skipped")) for name in JOB_NAMES}
        jobs["activity_digest"] = digest
        scheduler = JobScheduler(jobs, claim_slot=store.claim_slot, outcome_sink=store.finish,
                                 clock=lambda: now, enabled_jobs={"activity_digest"})
        assert len(scheduler.tick()) == 1
        again = JobScheduler(jobs, claim_slot=store.claim_slot, outcome_sink=store.finish,
                             clock=lambda: now, enabled_jobs={"activity_digest"})
        assert again.tick() == () and calls == [1]  # The saved claim blocks a restart rerun.
        with engine.connect() as connection:
            kinds = [row.kind for row in connection.execute(select(activity_events))]
            assert connection.execute(select(push_deliveries)).first() is None
        assert sorted(kinds) == ["activity.digest", "activity_digest", "stockx_sync"]
        assert pushed == []  # The job's own outcome is never a routine push.
    finally:
        engine.dispose()
