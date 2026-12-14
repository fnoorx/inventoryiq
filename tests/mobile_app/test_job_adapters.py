"""Only injected fake callbacks and temporary SQLite Activity storage run here."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from mobile_app.job_adapters import (
    BACKFILL_ISSUES, LINK_ISSUES, RECONCILE_ISSUES, SHEET_ISSUES,
    daily_sync_result, guarded_live_repricer_result, isolated_job_callbacks, order_sync_result,
    repricer_result,
)
from mobile_app.job_scheduler import JOB_NAMES, JobResult, JobScheduler
from mobile_app.activity import ActivityBrowser
from services.app_job_runs import JobRunStore
from services.daily_sync import DailySyncResult, STEPS
from services.database_tables import metadata
from services.inventory_reconcile import ReconcileResult
from services.inventory_service import InventoryBackfillResult
from services.repricer_run import RepricerPreview, RepricerRunResult
from services.repricer_live import LiveOutcome
from services.sheet_unit_writer import SheetWriteResult
from services.stockx_listing_link import ListingLinkResult
from services.stockx_order_sheet_sync import StockxOrderSyncResult


PRIVATE = "secret-token; customer@example.com; 123 Street; signed-provider-url"
NOW = datetime(2026, 11, 14, 12, tzinfo=timezone.utc)


def daily():
    return DailySyncResult(
        sheet_retry=SheetWriteResult(), backfill=InventoryBackfillResult(),
        reconcile_preview=ReconcileResult(), links=ListingLinkResult(applied=True),
        completed=list(STEPS),
    )


def shadow(**kwargs):
    return RepricerRunResult("test-run", "schedule", "completed", "", preview=RepricerPreview(), **kwargs)


def callbacks(daily_result=None, orders=None, repricer=None):
    return isolated_job_callbacks(
        scope="isolated_test", daily_sync=lambda: daily_result or daily(),
        order_sync=lambda: orders or StockxOrderSyncResult(sheet_retry=SheetWriteResult()),
        shadow_repricer=repricer or (lambda trigger, live: shadow()),
    )


def test_construction_does_not_run_callbacks_and_repricer_explicitly_disables_live(monkeypatch):
    calls = []

    def repricer(trigger, *, live):
        calls.append((trigger, live))
        return shadow()

    monkeypatch.setenv("REPRICER_LIVE_ENABLED", "1")
    jobs = callbacks(repricer=repricer)
    assert set(jobs) == set(JOB_NAMES)
    assert calls == []
    assert jobs["repricer_morning"]().status == "succeeded"
    assert jobs["repricer_evening"]().status == "succeeded"
    assert calls == [("schedule", False), ("schedule", False)]
    with pytest.raises(ValueError, match="isolated_test"):
        isolated_job_callbacks(scope="production", daily_sync=repricer,
                               order_sync=repricer, shadow_repricer=repricer)


def test_all_no_change_jobs_succeed_with_explicit_no_change_summary():
    jobs = callbacks()
    assert "No inventory changes" in jobs["inventory_daily"]().summary
    assert "No sales needed" in jobs["stockx_orders"]().summary
    assert "No price changes were suggested" in jobs["repricer_morning"]().summary
    assert all(job().status == "succeeded" for name, job in jobs.items() if name != "activity_digest")


def test_daily_sync_aggregates_actual_applied_counts_without_raw_record_data():
    result = daily()
    result.backfill.assigned = [{"inventory_id": PRIVATE}]
    result.reconcile = ReconcileResult(applied=True, applied_ids=[PRIVATE])
    result.links.linked = [{"provider": PRIVATE}]
    mapped = daily_sync_result(result)
    assert mapped.status == "succeeded"
    assert "Assigned units: 1" in mapped.detail
    assert "Reconciled units: 1" in mapped.detail
    assert PRIVATE not in repr(mapped)


def test_daily_failure_never_claims_earlier_writes_were_rolled_back():
    result = daily()
    result.failed_step, result.error = PRIVATE, PRIVATE
    mapped = daily_sync_result(result)
    assert mapped.status == "failed"
    assert "stopped before all steps completed" in mapped.summary
    assert PRIVATE not in repr(mapped)


@pytest.mark.parametrize("field", BACKFILL_ISSUES)
def test_daily_backfill_uncertainty_needs_review(field):
    result = daily()
    setattr(result.backfill, field, [PRIVATE])
    assert daily_sync_result(result).status == "needs_review"


@pytest.mark.parametrize("field", RECONCILE_ISSUES)
def test_daily_reconcile_uncertainty_needs_review(field):
    result = daily()
    setattr(result.reconcile_preview, field, [PRIVATE])
    assert daily_sync_result(result).status == "needs_review"


def test_daily_blank_text_cells_need_review_without_exposing_cell_data():
    result = daily()
    result.reconcile_preview.blank_text_cells = [{"value": PRIVATE}]
    mapped = daily_sync_result(result)
    assert mapped.status == "needs_review"
    assert mapped.summary == "Inventory sync needs review."
    assert PRIVATE not in repr(mapped)


@pytest.mark.parametrize("field", LINK_ISSUES)
def test_daily_listing_uncertainty_needs_review(field):
    result = daily()
    setattr(result.links, field, [PRIVATE])
    assert daily_sync_result(result).status == "needs_review"


@pytest.mark.parametrize("field", SHEET_ISSUES)
def test_any_pending_sheet_write_problem_is_reviewed_by_each_job(field):
    sheet = SheetWriteResult()
    setattr(sheet, field, [PRIVATE])
    sync = daily()
    sync.sheet_retry = sheet
    assert daily_sync_result(sync).status == "needs_review"
    assert order_sync_result(StockxOrderSyncResult(sheet_retry=sheet)).status == "needs_review"
    assert repricer_result(shadow(min_ask_sheet=sheet)).status == "needs_review"


def test_large_or_unapplied_reconcile_is_not_reported_as_success():
    result = daily()
    result.reconcile_held = True
    assert daily_sync_result(result).status == "needs_review"
    result.reconcile_held = False
    result.reconcile_preview.changes = [object()]
    assert daily_sync_result(result).status == "needs_review"
    result.reconcile = ReconcileResult(applied=False)
    assert daily_sync_result(result).status == "needs_review"
    assert daily_sync_result(DailySyncResult()).status == "needs_review"


def test_order_summary_reports_recorded_and_pending_sales_without_exposing_orders():
    result = StockxOrderSyncResult(
        updated=[SimpleNamespace(sheet_written=False, order_number=PRIVATE)],
        missing_data=[{"order": {"address": PRIVATE}}], unmatched=[{"reason": PRIVATE}],
        already_processed=[PRIVATE], sheet_retry=SheetWriteResult(),
    )
    mapped = order_sync_result(result)
    assert mapped.status == "needs_review"
    assert "Recorded sales: 1" in mapped.detail
    assert "Sales pending sheet update: 1" in mapped.detail
    assert PRIVATE not in repr(mapped)
    result.updated[0].sheet_written = True
    result.missing_data.clear()
    result.unmatched.clear()
    assert order_sync_result(result).status == "succeeded"


def test_order_sync_without_pending_sheet_flush_result_needs_review():
    mapped = order_sync_result(StockxOrderSyncResult())
    assert mapped.status == "needs_review"
    assert "No sales needed" not in mapped.summary


@pytest.mark.parametrize("field", ["link_error", "min_ask_skipped", "live_skipped"])
def test_shadow_partial_failure_is_reviewed_without_error_body(field):
    result = shadow(**{field: PRIVATE})
    mapped = repricer_result(result)
    assert mapped.status == "needs_review"
    assert PRIVATE not in repr(mapped)


@pytest.mark.parametrize("field", ["market_errors", "payout_errors"])
def test_shadow_read_failures_are_reviewed_without_provider_body(field):
    result = shadow()
    setattr(result.preview, field, [PRIVATE])
    assert repricer_result(result).status == "needs_review"
    assert PRIVATE not in repr(repricer_result(result))


def test_repricer_recommendations_flags_missing_cost_and_unexpected_live_results():
    result = shadow()
    decision = SimpleNamespace(action="would_lower", reason=None, flagged=False, detail=PRIVATE)
    result.preview.decisions = [decision]
    mapped = repricer_result(result)
    assert mapped.status == "succeeded"
    assert "Suggested decreases: 1" in mapped.detail
    assert PRIVATE not in repr(mapped)
    decision.flagged = True
    assert repricer_result(result).status == "needs_review"
    decision.flagged, decision.action, decision.reason = False, "hold", "no_floor"
    assert repricer_result(result).status == "needs_review"
    result.live_mode = True
    mapped = repricer_result(result)
    assert mapped.status == "needs_review"
    assert "Unexpected live" in mapped.summary
    assert "No prices changed" not in mapped.summary


def test_guarded_live_result_preserves_verified_and_uncertain_attempt_counts():
    from decimal import Decimal

    decisions = [
        SimpleNamespace(action="would_lower", reason=None, flagged=False, listing_id=listing)
        for listing in ("listing-a", "listing-b")
    ]
    outcomes = [
        LiveOutcome("INV-000001", listing, Decimal("180"), Decimal("170"), status, PRIVATE)
        for listing, status in (("listing-a", "confirmed"), ("listing-b", "uncertain"))
    ]
    result = RepricerRunResult(
        "1234567890abcdef1234567890abcdef", "schedule", "completed", NOW.isoformat(),
        preview=RepricerPreview(decisions=decisions), live_outcomes=outcomes,
        live_mode=True, min_ask_sheet=SheetWriteResult(),
    )
    mapped = guarded_live_repricer_result(result)
    assert mapped.status == "needs_review"
    assert "Verified price changes: 1" in mapped.detail
    assert "Unresolved updates: 1" in mapped.detail
    assert "No price" not in mapped.summary
    assert PRIVATE not in repr(mapped)

    result.live_outcomes[1] = LiveOutcome(
        "INV-000002", "listing-b", Decimal("180"), Decimal("170"), "confirmed", PRIVATE,
    )
    mapped = guarded_live_repricer_result(result)
    assert mapped.status == "succeeded"
    assert "Verified price changes: 2" in mapped.detail


def test_guarded_live_result_rejects_shadow_or_malformed_identity_without_exposure():
    result = shadow()
    assert guarded_live_repricer_result(result).status == "needs_review"
    result.live_mode = True
    assert guarded_live_repricer_result(result).status == "needs_review"
    assert PRIVATE not in repr(guarded_live_repricer_result(result))


def test_guarded_live_result_persists_actionable_activity_without_replaying_pricing(tmp_path):
    from decimal import Decimal

    path = tmp_path / "live-result-only.sqlite3"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    metadata.create_all(engine)
    store = JobRunStore(engine)
    run = RepricerRunResult(
        "1234567890abcdef1234567890abcdef", "schedule", "completed", NOW.isoformat(),
        preview=RepricerPreview(decisions=[SimpleNamespace(
            action="would_lower", reason=None, flagged=False, listing_id="listing-a")]),
        live_outcomes=[LiveOutcome("INV-000001", "listing-a", Decimal("180"), Decimal("170"),
                                   "submitted", PRIVATE)],
        live_mode=True, min_ask_sheet=SheetWriteResult(),
    )
    called = []
    jobs = {name: (lambda: JobResult("skipped")) for name in JOB_NAMES}

    def summarize_only():
        called.append("summarize")
        return guarded_live_repricer_result(run)

    jobs["repricer_morning"] = summarize_only
    at_nine_toronto = NOW.replace(hour=14)
    scheduler = JobScheduler(jobs, claim_slot=store.claim_slot, outcome_sink=store.finish,
                             clock=lambda: at_nine_toronto)
    try:
        outcome, = scheduler.tick()
        assert scheduler.tick() == ()
        assert called == ["summarize"]
        assert outcome.status == "needs_review"
        event, = ActivityBrowser(engine).browse()["events"]
        assert "Unresolved updates: 1" in event["detail"]
        assert "Verified price changes: 0" in event["detail"]
        assert PRIVATE not in repr(event)
    finally:
        engine.dispose()


@pytest.mark.parametrize("status", ["failed", "skipped", "unrecognized"])
def test_repricer_noncompleted_status_preserves_failure_or_uncertainty(status):
    result = shadow()
    result.status, result.note = status, PRIVATE
    mapped = repricer_result(result)
    assert mapped.status == ("needs_review" if status == "unrecognized" else status)
    assert PRIVATE not in repr(mapped)


def test_missing_results_and_bad_collections_do_not_become_success():
    for mapper in (daily_sync_result, order_sync_result, repricer_result):
        assert mapper(None).status == "needs_review"
    result = StockxOrderSyncResult()
    result.updated = PRIVATE
    with pytest.raises(ValueError, match="collection"):
        order_sync_result(result)


def test_scheduler_bridge_persists_safe_activity_once_and_reports_callback_failure(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'activity.db').as_posix()}")
    metadata.create_all(engine)
    store = JobRunStore(engine)

    def sink(outcome):
        store.finish(outcome)
        store.finish(outcome)

    result = StockxOrderSyncResult(unmatched=[{"reason": PRIVATE}])
    scheduler = JobScheduler(callbacks(orders=result), claim_slot=store.claim_slot,
                             outcome_sink=sink, clock=lambda: NOW)
    try:
        outcomes = scheduler.tick()
        assert len(outcomes) == 1
        assert outcomes[0].status == "needs_review"
        events = ActivityBrowser(engine).browse()["events"]
        assert len(events) == 1
        assert events[0]["severity"] == "warning"
        assert "Unmatched orders: 1" in events[0]["detail"]
        assert PRIVATE not in repr(events)

        def fail():
            raise RuntimeError(PRIVATE)

        jobs = callbacks()
        jobs["stockx_orders"] = fail
        failing = JobScheduler(jobs, claim_slot=store.claim_slot, outcome_sink=sink, clock=lambda: NOW)
        # A second isolated slot key avoids intentionally conflicting status on
        # the same Activity record; an already claimed production slot never reruns.
        later = NOW.replace(hour=15)
        failing.tick(later)
        events = ActivityBrowser(engine).browse()["events"]
        assert len(events) == 2
        assert events[0]["status"] == "failed"
        assert events[0]["severity"] == "error"
        assert PRIVATE not in repr(events)
    finally:
        engine.dispose()


def test_order_sync_detail_names_each_sale_and_problem_order_without_raw_orders():
    from decimal import Decimal
    from types import SimpleNamespace
    from mobile_app.job_adapters import order_sync_result
    from mobile_app.job_scheduler import MAX_DETAIL_LENGTH
    sale = SimpleNamespace(inventory_id="INV-001234", product_name="Brand SampleX 3", style_code="ZZ0028-903",
                           size="9W", payout=Decimal("173.00"), profit=Decimal("50.5"), sheet_written=False)
    result = SimpleNamespace(
        updated=[sale], already_processed=[], sheet_retry=SimpleNamespace(written={}),
        unmatched=[{"order_number": "12345678-90", "style_code": "ZZ0001-903", "size": "10",
                    "reason": "no Inventory, Consigned or Pending unit of this style and size"}],
        missing_data=[{"reason": "missing orderNumber", "order": {"buyer": "secret-customer"}}])
    detail = order_sync_result(result).detail
    assert "Sold INV-001234: Brand SampleX 3 size 9W · payout $173.00 · profit $50.50" in detail
    assert "Sheet pending" not in detail
    assert "Unmatched order 12345678-90: ZZ0001-903 size 10 · no unsold unit of this style and size" in detail
    assert "Order unknown: missing orderNumber" in detail
    assert "secret-customer" not in detail
    many = SimpleNamespace(**{**vars(result), "updated": [sale] * 60})
    long = order_sync_result(many).detail
    assert len(long) <= MAX_DETAIL_LENGTH and long.splitlines()[-1].endswith("more")
