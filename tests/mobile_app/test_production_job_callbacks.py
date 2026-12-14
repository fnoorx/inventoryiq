"""Existing business job semantics are planned with fake services only."""

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from mobile_app.production_job_callbacks import BusinessJobServices, prepared_business_callbacks
from services.daily_sync import DailySyncResult, STEPS
from services.inventory_reconcile import ReconcileResult
from services.inventory_service import InventoryBackfillResult
from services.repricer_live import LiveOutcome
from services.repricer_run import RepricerPreview, RepricerRunResult
from services.sheet_unit_writer import SheetWriteResult
from services.stockx_listing_link import ListingLinkResult
from services.stockx_order_sheet_sync import StockxOrderSyncResult


NOW = datetime(2026, 11, 14, 14, tzinfo=timezone.utc)
PRIVATE = "Bearer secret customer@example.com"


def daily():
    return DailySyncResult(completed=list(STEPS), sheet_retry=SheetWriteResult(),
        backfill=InventoryBackfillResult(), reconcile_preview=ReconcileResult(),
        links=ListingLinkResult(applied=True))


def live_run(*, live):
    decision = SimpleNamespace(action="would_lower", reason=None, flagged=False, listing_id="listing-a")
    outcome = LiveOutcome("INV-000001", "listing-a", Decimal("180.00"), Decimal("170.00"),
                          "confirmed", PRIVATE)
    return RepricerRunResult(
        "1234567890abcdef1234567890abcdef", "schedule", "completed", NOW.isoformat(),
        preview=RepricerPreview(decisions=[decision] if live else []),
        live_outcomes=[outcome] if live else [], live_mode=live,
        min_ask_sheet=SheetWriteResult(),
    )


def bindings(calls):
    def token():
        calls.append("token")

    def inventory():
        calls.append("daily")
        return daily()

    def orders():
        calls.append("orders")
        return StockxOrderSyncResult(sheet_retry=SheetWriteResult())

    def repricer(trigger, *, live):
        calls.append((trigger, live))
        return live_run(live=live)

    return BusinessJobServices(token, inventory, orders, repricer)


def environment(**overrides):
    return {"REPRICER_LIVE_ENABLED": "1", "REPRICER_SCHEDULE_ENABLED": "1",
            "STOCKX_SYNC_POLL_ENABLED": "1", **overrides}


def enabled_plan(calls, env=None):
    return prepared_business_callbacks(
        services=bindings(calls), environment=env if env is not None else environment(),
        enabled=True, previous_owner_stopped=True, order_poll_policy_reviewed=True,
    )


def test_default_off_does_not_call_or_import_business_services():
    calls = []
    plan = prepared_business_callbacks(services=bindings(calls), environment=environment())
    assert plan.enabled_jobs == frozenset()
    assert plan.repricer_live_mode_at_build is True
    assert calls == []
    with pytest.raises(RuntimeError, match="disabled"):
        plan.callbacks["repricer_morning"]()
    assert calls == []


def test_enabled_plan_preserves_live_scheduled_repricer_and_token_before_each_job():
    calls = []
    plan = enabled_plan(calls)
    assert plan.enabled_jobs == {"inventory_daily", "stockx_orders", "repricer_morning", "repricer_evening"}
    assert plan.order_poll_interval_minutes == 180
    assert plan.order_poll_phase == "relative_180m_saved_claim"
    assert plan.repricer_live_mode_at_build is True
    assert calls == []
    assert plan.callbacks["inventory_daily"]().status == "succeeded"
    assert plan.callbacks["stockx_orders"]().status == "succeeded"
    result = plan.callbacks["repricer_morning"]()
    assert result.status == "succeeded"
    assert "Verified price changes: 1" in result.detail
    assert PRIVATE not in repr(result)
    assert calls == ["token", "daily", "token", "orders", "token", ("schedule", True)]


def test_shadow_gate_is_read_per_run_and_never_claims_live_price_change():
    calls, env = [], environment()
    plan = enabled_plan(calls, env)
    env["REPRICER_LIVE_ENABLED"] = "0"
    result = plan.callbacks["repricer_evening"]()
    assert result.status == "succeeded"
    assert "No price changes" in result.summary
    assert calls == ["token", ("schedule", False)]
    env["REPRICER_LIVE_ENABLED"] = "invalid"
    with pytest.raises(ValueError, match="REPRICER_LIVE_ENABLED"):
        plan.callbacks["repricer_evening"]()
    assert calls == ["token", ("schedule", False)]


def test_disabled_schedule_switches_do_not_call_tokens_or_services():
    calls = []
    plan = enabled_plan(calls, environment(REPRICER_SCHEDULE_ENABLED="0", STOCKX_SYNC_POLL_ENABLED="0"))
    assert plan.enabled_jobs == {"inventory_daily"}
    for name in ("stockx_orders", "repricer_morning", "repricer_evening"):
        with pytest.raises(RuntimeError, match="disabled"):
            plan.callbacks[name]()
    assert calls == []
    assert plan.callbacks["inventory_daily"]().status == "succeeded"


def test_evening_only_handoff_runs_only_evening_slot():
    calls = []
    plan = prepared_business_callbacks(
        services=bindings(calls), environment=environment(), enabled=True,
        previous_owner_stopped=True, requested_jobs=frozenset({"repricer_evening"}),
    )
    with pytest.raises(RuntimeError, match="disabled"):
        plan.callbacks["repricer_morning"]()
    assert plan.callbacks["repricer_evening"]().status == "succeeded"
    assert calls == ["token", ("schedule", True)]


def test_owner_and_poll_phase_review_are_required_before_enabling():
    services = bindings([])
    with pytest.raises(ValueError, match="previous writer"):
        prepared_business_callbacks(services=services, environment=environment(), enabled=True)
    with pytest.raises(ValueError, match="cadence and restart policy"):
        prepared_business_callbacks(services=services, environment=environment(), enabled=True,
                                    previous_owner_stopped=True)
    with pytest.raises(ValueError, match="180-minute"):
        prepared_business_callbacks(services=services,
            environment=environment(STOCKX_SYNC_POLL_INTERVAL_MINUTES="90"),
            enabled=True, previous_owner_stopped=True, order_poll_policy_reviewed=True)
    with pytest.raises(ValueError, match="REPRICER_SCHEDULE_ENABLED"):
        prepared_business_callbacks(services=services,
            environment=environment(REPRICER_SCHEDULE_ENABLED="maybe"))
    equivalent = prepared_business_callbacks(services=services,
        environment=environment(STOCKX_SYNC_POLL_INTERVAL_MINUTES="180.0"),
        enabled=True, previous_owner_stopped=True, order_poll_policy_reviewed=True)
    assert equivalent.order_poll_interval_minutes == 180


def test_token_failure_stops_callback_before_any_business_work():
    calls = []

    def token_failure():
        calls.append("token")
        raise RuntimeError(PRIVATE)

    services = bindings(calls)
    services = BusinessJobServices(token_failure, services.daily_sync, services.order_sync,
                                    services.run_repricer)
    plan = prepared_business_callbacks(services=services, environment=environment(), enabled=True,
        previous_owner_stopped=True, order_poll_policy_reviewed=True)
    for name in ("inventory_daily", "stockx_orders", "repricer_morning"):
        with pytest.raises(RuntimeError):
            plan.callbacks[name]()
    assert calls == ["token", "token", "token"]


@pytest.mark.parametrize("job", ["inventory_daily", "stockx_orders", "repricer_morning"])
def test_exception_after_service_starts_requires_review_without_provider_text(job):
    calls = []

    def uncertain(*args, **kwargs):
        calls.append("external write may have happened")
        raise RuntimeError(PRIVATE)

    original = bindings(calls)
    services = BusinessJobServices(original.ensure_valid_token, uncertain, uncertain, uncertain)
    plan = prepared_business_callbacks(services=services, environment=environment(), enabled=True,
        previous_owner_stopped=True, order_poll_policy_reviewed=True)
    result = plan.callbacks[job]()
    assert result.status == "needs_review"
    assert "Check external systems" in result.summary
    assert PRIVATE not in repr(result)
    assert calls == ["token", "external write may have happened"]


def test_app_repricer_slots_follow_the_saved_mode_instead_of_the_environment(tmp_path):
    from mobile_app.production_job_callbacks import AppScheduledRepricer
    from services.repricer_app import RepricerControls
    from services.repricer_ghost import run_ghost
    from services.repricer_log import RepricerLog
    from tests.services.test_repricer_live import LISTING_ID, LiveReader, Repository
    from tests.services.test_repricer_run import linked
    from tests.services.test_repricer_shadow_run import sheet

    calls = []
    log = RepricerLog(tmp_path / "app.sqlite3")
    controls = RepricerControls(log)
    reader = LiveReader()
    repository = Repository(linked("INV-000001", LISTING_ID))
    ghost = lambda request_id: run_ghost(request_id, reader=reader, repository=repository,
                                         sheet=sheet("INV-000001"), log=log, trigger="app_schedule_ghost")

    def active(gate):
        calls.append(("active", gate()))
        return live_run(live=True)

    def plan(approved):
        return prepared_business_callbacks(
            services=bindings(calls), environment=environment(REPRICER_LIVE_ENABLED="0"), enabled=True,
            previous_owner_stopped=True, order_poll_policy_reviewed=True,
            app_repricer=AppScheduledRepricer(controls, log, ghost, active, approved))

    ghost_result = plan(False).callbacks["repricer_morning"]()
    assert ghost_result.status == "succeeded" and "1 suggested decreases" in ghost_result.summary
    assert reader.patches == [] and ("schedule", True) not in calls
    assert ghost_result == plan(False).callbacks["repricer_morning"]()  # same slot: no second run
    controls.change("schedule_mode", "active", expected_version=0, request_id="a" * 32, changed_by="owner")
    assert plan(False).callbacks["repricer_evening"]().status == "needs_review"  # not approved: Ghost only
    assert plan(True).callbacks["repricer_morning"]().status == "succeeded"
    assert calls[-1] == ("active", None)
    controls.change("schedule_mode", "off", expected_version=1, request_id="b" * 32, changed_by="owner")
    off = plan(True).callbacks["repricer_morning"]()
    assert off.status == "skipped" and "Off" in off.summary
    assert reader.patches == []
