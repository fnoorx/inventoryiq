"""Production composition remains inert without an approved handoff."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from mobile_app.production_business_runtime import ProductionJobHandoff, build_prepared_job_runtime
from mobile_app.production_job_callbacks import BusinessJobServices
from mobile_app.push_delivery import PushDeliveryStore
from services.repricer_run import RepricerPreview, RepricerRunResult


@pytest.fixture
def web():
    # URL construction does not open a connection or read any database.
    engine = create_engine("postgresql+psycopg://unused:unused@127.0.0.1:5432/unused")
    try:
        yield SimpleNamespace(engine=engine)
    finally:
        engine.dispose()


def services(calls):
    def touch(label):
        calls.append(label)
        raise AssertionError("No business service may run during composition.")

    return BusinessJobServices(
        lambda: touch("token"), lambda: touch("daily"),
        lambda: touch("orders"), lambda *a, **k: touch("repricer"),
    )


def environment(**overrides):
    return {"REPRICER_LIVE_ENABLED": "1", "REPRICER_SCHEDULE_ENABLED": "1",
            "STOCKX_SYNC_POLL_ENABLED": "1", **overrides}


def handoff(**overrides):
    return ProductionJobHandoff(old_owner_stopped=True, **overrides)


def test_read_only_stage_requires_jobs_flag_off_and_cannot_recover_claims(web):
    calls = []
    with pytest.raises(ValueError, match="at least one"):
        build_prepared_job_runtime(web, handoff=handoff(),
            services=services(calls), environment=environment())
    assert calls == []


def test_separately_selected_live_repricer_requires_explicit_live_handoff(web):
    calls = []
    selected = frozenset({"repricer_morning", "repricer_evening"})
    with pytest.raises(ValueError, match="Guarded live repricing"):
        build_prepared_job_runtime(web, handoff=handoff(jobs_to_start=selected),
            services=services(calls), environment=environment())
    runtime = build_prepared_job_runtime(web,
        handoff=handoff(jobs_to_start=selected, live_repricing_approved=True),
        services=services(calls), environment=environment())
    assert runtime._scheduler._enabled_jobs == selected
    assert calls == []


def test_order_poll_requires_policy_review_and_respects_old_disable_switch(web):
    calls = []
    selected = frozenset({"stockx_orders"})
    with pytest.raises(ValueError, match="cadence and restart policy"):
        build_prepared_job_runtime(web, handoff=handoff(jobs_to_start=selected),
            services=services(calls), environment=environment())
    old_poll = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
    runtime = build_prepared_job_runtime(web,
        handoff=handoff(jobs_to_start=selected, order_poll_policy_reviewed=True,
                        previous_order_poll_at=old_poll),
        services=services(calls), environment=environment())
    assert runtime._scheduler._enabled_jobs == selected
    assert runtime._initial_order_poll_at == old_poll
    with pytest.raises(ValueError, match="timezone-aware"):
        build_prepared_job_runtime(web,
            handoff=handoff(jobs_to_start=selected, order_poll_policy_reviewed=True,
                            previous_order_poll_at=old_poll.replace(tzinfo=None)),
            services=services(calls), environment=environment())
    with pytest.raises(ValueError, match="enabled by the existing schedule switches"):
        build_prepared_job_runtime(web,
            handoff=handoff(jobs_to_start=selected, order_poll_policy_reviewed=True),
            services=services(calls), environment=environment(STOCKX_SYNC_POLL_ENABLED="0"))
    assert calls == []


def test_old_owner_engine_and_known_job_guards_precede_construction(web):
    calls = []
    with pytest.raises(ValueError, match="previous writer"):
        build_prepared_job_runtime(web, handoff=ProductionJobHandoff(),
            services=services(calls), environment=environment())
    with pytest.raises(ValueError, match="known"):
        build_prepared_job_runtime(web, handoff=handoff(jobs_to_start=frozenset({"other"})),
            services=services(calls), environment=environment())
    sqlite = create_engine("sqlite:///:memory:")
    try:
        with pytest.raises(ValueError, match="PostgreSQL engine"):
            build_prepared_job_runtime(SimpleNamespace(engine=sqlite),
                handoff=handoff(jobs_to_start=frozenset({"inventory_daily"})),
                services=services(calls), environment=environment())
    finally:
        sqlite.dispose()
    assert calls == []


def test_reviewed_live_switch_is_frozen_for_this_owner(web, monkeypatch):
    captured, calls = {}, []

    def capture(callbacks, **kwargs):
        captured.update(callbacks)
        return SimpleNamespace()

    def run_repricer(trigger, *, live):
        calls.append((trigger, live))
        return RepricerRunResult("test-run", trigger, "completed", "",
                                 preview=RepricerPreview(), live_mode=live)

    monkeypatch.setattr("mobile_app.production_business_runtime.PreparedProductionJobRuntime", capture)
    bindings = BusinessJobServices(lambda: calls.append("token"), lambda: None,
                                   lambda: None, run_repricer)
    configured = environment(REPRICER_LIVE_ENABLED="0")
    build_prepared_job_runtime(web,
        handoff=handoff(jobs_to_start=frozenset({"repricer_morning"})),
        services=bindings, environment=configured)
    configured["REPRICER_LIVE_ENABLED"] = "1"
    assert captured["repricer_morning"]().status == "succeeded"
    assert calls == ["token", ("schedule", False)]


def test_approved_outbox_is_bound_to_job_activity_without_sending(web, monkeypatch):
    calls = []
    endpoint = "https://web.push.apple.com/test-device"
    sender = SimpleNamespace(send_action=lambda *_: (_ for _ in ()).throw(AssertionError("No send")))
    outbox = PushDeliveryStore(
        web.engine, owner="owner-1", sender=sender, enabled=True,
        routine_enabled=True, approved_endpoints=frozenset({endpoint}),
    )
    monkeypatch.setattr("mobile_app.production_business_runtime.enqueue_activity_push",
                        lambda connection, **kwargs: calls.append(kwargs))
    runtime = build_prepared_job_runtime(web,
        handoff=handoff(jobs_to_start=frozenset({"inventory_daily"})),
        services=services([]), environment=environment(), push_outbox=outbox)
    reviewed_ids = outbox.approved_subscription_ids
    outbox.owner = "unreviewed-owner"
    outbox.routine_enabled = False
    outbox.approved_subscription_ids = frozenset({"unreviewed-device"})
    runtime._store._enqueue_actionable(None, 7)
    runtime._store._enqueue_routine(None, 8)
    assert [call["event_id"] for call in calls] == [7, 8]
    assert [call["routine_enabled"] for call in calls] == [False, True]
    assert all(call["owner"] == "owner-1" for call in calls)
    assert all(call["approved_subscription_ids"] == reviewed_ids
               for call in calls)

    unreviewed = PushDeliveryStore(web.engine, owner="owner-1", sender=sender, enabled=True)
    with pytest.raises(ValueError, match="approved owner-bound"):
        build_prepared_job_runtime(web,
            handoff=handoff(jobs_to_start=frozenset({"inventory_daily"})),
            services=services([]), environment=environment(), push_outbox=unreviewed)
