"""Guarded repricer result observation with a disposable, explicit Activity DB."""

from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select

from services.database_tables import activity_events, metadata
from services.repricer_activity import IsolatedRepricerActivity, repricer_activity_event
from services.repricer_live import LiveOutcome
from services.repricer_run import RepricerPreview, RepricerRunResult
from services.repricer_target import TargetDecision
from services.sheet_unit_writer import SheetWriteResult
from services.stockx_listing_link import ListingLinkResult


PRIVATE = "customer@example.com token=secret https://provider.invalid/private?signature=secret"
RUN_ID = "1234567890abcdef1234567890abcdef"


def run(*, live=False, status="completed", decisions=(), outcomes=(), **kwargs):
    return RepricerRunResult(
        RUN_ID, "schedule" if live else "manual", status, "2026-11-14T09:00:00-05:00",
        note=PRIVATE, live_mode=live,
        preview=RepricerPreview(decisions=list(decisions)),
        live_outcomes=list(outcomes), min_ask_sheet=SheetWriteResult(), **kwargs,
    )


def decision(action="would_lower", **kwargs):
    return TargetDecision("listing-a", "INV-000001", action, detail=PRIVATE,
                          current_ask=Decimal("180.00"), proposed=Decimal("170.00"), **kwargs)


def outcome(status="confirmed"):
    return LiveOutcome("INV-000001", "listing-a", Decimal("180.00"), Decimal("170.00"), status, PRIVATE)


@pytest.fixture
def storage(tmp_path):
    path = tmp_path / "repricer-activity.sqlite3"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    metadata.create_all(engine)
    try:
        yield engine, path
    finally:
        engine.dispose()


def recorder(storage):
    engine, path = storage
    return IsolatedRepricerActivity(engine, enabled=True, scope="isolated_test", test_database_path=path)


def snapshots(engine):
    with engine.connect() as connection:
        return {table.name: [tuple(row) for row in connection.execute(select(table))]
                for table in metadata.sorted_tables}


def test_default_off_ignores_results_engines_and_production_environment(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://do-not-connect.invalid/production")
    monkeypatch.setenv("INVENTORYIQ_REPRICER_ACTIVITY_ENABLED", "1")
    assert IsolatedRepricerActivity(object()).record_result(object()) is None


def test_live_and_shadow_record_once_across_restart_only_activity_changes(storage, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://do-not-connect.invalid/production")
    engine, _ = storage
    before = snapshots(engine)
    result = run(live=True, decisions=[decision()], outcomes=[outcome()])
    original = repr(result)
    event = recorder(storage).record_result(result)
    assert recorder(storage).record_result(result) == event
    shadow = run(decisions=[decision()])
    shadow.run_id = "a" * 32
    recorder(storage).record_result(shadow)
    after = snapshots(engine)
    assert {name for name in before if before[name] != after[name]} == {"activity_events"}
    assert len(after["activity_events"]) == 2
    assert event["event_key"] == f"repricer.run:{RUN_ID}"
    assert event["status"] == "succeeded" and event["severity"] == "info"
    assert "Verified price changes: 1" in event["detail"]
    assert "Started (UTC): 2026-11-14T14:00:00+00:00" in event["detail"]
    assert PRIVATE not in repr(after)
    assert "listing-a" not in repr(after)
    assert repr(result) == original


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("status", ["failed", "skipped"])
def test_failure_and_skip_have_safe_summaries_without_rollback_claims(live, status):
    event = repricer_activity_event(run(live=live, status=status))
    assert event["status"] == status
    assert event["severity"] == ("error" if status == "failed" else "info")
    assert PRIVATE not in repr(event)
    assert "No price" not in event["summary"]


@pytest.mark.parametrize("status,label", [
    ("held", "Live preflight holds: 1"), ("failed", "Rejected updates: 1"),
    ("submitted", "Unresolved updates: 1"), ("uncertain", "Unresolved updates: 1"),
    ("prepared", "Unresolved updates: 1"), (PRIVATE, "Unknown outcomes: 1"),
])
def test_nonconfirmed_live_outcomes_are_reviewable_and_redacted(status, label):
    event = repricer_activity_event(run(live=True, decisions=[decision()], outcomes=[outcome(status)]))
    assert event["status"] == "needs_review" and event["severity"] == "warning"
    assert label in event["detail"]
    assert "before retrying" in event["summary"] and "No price" not in event["summary"]
    assert PRIVATE not in repr(event)


def test_partial_live_result_preserves_verified_and_unresolved_counts():
    result = run(live=True, decisions=[decision(), replace(decision(), listing_id="listing-b")],
                 outcomes=[outcome(), replace(outcome("uncertain"), listing_id="listing-b")])
    event = repricer_activity_event(result)
    assert event["status"] == "needs_review"
    assert "Verified price changes: 1" in event["detail"]
    assert "Unresolved updates: 1" in event["detail"]


@pytest.mark.parametrize("outcomes", [[], [outcome(), outcome()], [replace(outcome(), listing_id="other")]])
def test_missing_duplicate_or_mismatched_outcomes_cannot_claim_success(outcomes):
    assert repricer_activity_event(run(live=True, decisions=[decision()], outcomes=outcomes))["status"] == "needs_review"


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("field", ["link_error", "min_ask_skipped", "live_skipped"])
def test_side_effect_warnings_are_not_hidden_or_copied(live, field):
    event = repricer_activity_event(run(live=live, **{field: PRIVATE}))
    assert event["status"] == "needs_review" and PRIVATE not in repr(event)


@pytest.mark.parametrize("live", [False, True])
def test_sheet_link_market_payout_and_flagged_warnings_need_review(live):
    variants = [run(live=live) for _ in range(5)]
    variants[0].min_ask_sheet.error = PRIVATE
    variants[1].links = ListingLinkResult(writes_skipped=PRIVATE)
    variants[2].preview.market_errors = [PRIVATE]
    variants[3].preview.payout_errors = [PRIVATE]
    variants[4].preview.decisions = [decision("hold", reason="daily_limit", flagged=True)]
    for result in variants:
        event = repricer_activity_event(result)
        assert event["status"] == "needs_review" and PRIVATE not in repr(event)


def test_routine_shadow_hold_and_no_change_live_result_succeed():
    shadow = repricer_activity_event(run(decisions=[decision("hold", reason="already_lowest")]))
    assert shadow["status"] == "succeeded" and "No price changes were suggested" in shadow["summary"]
    live = repricer_activity_event(run(live=True))
    assert live["status"] == "succeeded" and "no price changes" in live["summary"]


@pytest.mark.parametrize("status", ["completed", "failed", "skipped"])
def test_inconsistent_outcomes_never_claim_skipped_failed_or_no_changes(status):
    event = repricer_activity_event(run(status=status, outcomes=[outcome()]))
    assert event["status"] == "needs_review"
    assert "No price" not in event["summary"]


@pytest.mark.parametrize("field,value", [
    ("preview", None), ("preview", object()), ("live_outcomes", PRIVATE), ("status", PRIVATE),
])
def test_malformed_outcome_is_generic_review_event(field, value):
    result = run(live=True)
    setattr(result, field, value)
    event = repricer_activity_event(result)
    assert event["status"] == "needs_review" and PRIVATE not in repr(event)


@pytest.mark.parametrize("field,value", [
    ("run_id", PRIVATE), ("run_id", None), ("trigger", PRIVATE),
    ("started_at", "2026-11-14T09:00:00"), ("started_at", PRIVATE),
    ("live_mode", "1"), ("live_mode", True),
])
def test_invalid_identity_rejected_without_activity_write(storage, field, value):
    result = run()
    setattr(result, field, value)
    before = snapshots(storage[0])
    with pytest.raises(ValueError):
        recorder(storage).record_result(result)
    assert snapshots(storage[0]) == before


def test_conflicting_retry_keeps_original_whole_database(storage):
    recorder(storage).record_result(run(live=True))
    before = snapshots(storage[0])
    with pytest.raises(ValueError, match="reused"):
        recorder(storage).record_result(run(live=True, live_skipped=PRIVATE))
    assert snapshots(storage[0]) == before


def test_failed_recording_rolls_back_then_can_retry_without_rerunning_repricer(storage, monkeypatch):
    import services.activity_events as module
    original = module.record_activity

    def fail_after_insert(connection, **event):
        original(connection, **event)
        raise RuntimeError("synthetic failure after insertion")

    monkeypatch.setattr(module, "record_activity", fail_after_insert)
    before = snapshots(storage[0])
    with pytest.raises(RuntimeError, match="synthetic"):
        recorder(storage).record_result(run(live=True))
    assert snapshots(storage[0]) == before
    monkeypatch.setattr(module, "record_activity", original)
    recorder(storage).record_result(run(live=True))
    assert len(snapshots(storage[0])["activity_events"]) == 1


def test_factory_rejects_missing_wrong_or_business_storage(storage, tmp_path, monkeypatch):
    engine, path = storage
    for scope, declared in (("production", path), (None, path), ("isolated_test", None),
                            ("isolated_test", tmp_path / "other.sqlite3")):
        with pytest.raises(ValueError):
            IsolatedRepricerActivity(engine, enabled=True, scope=scope, test_database_path=declared)
    with pytest.raises(ValueError):
        IsolatedRepricerActivity(enabled="1")
    postgres = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    with pytest.raises(ValueError):
        IsolatedRepricerActivity(postgres, enabled=True, scope="isolated_test", test_database_path=path)
    monkeypatch.setattr("services.repricer_activity.DEFAULT_SQLITE_PATH", path)
    with pytest.raises(ValueError):
        recorder(storage)


def test_constructor_does_not_initialize_or_migrate_existing_file(tmp_path):
    path = tmp_path / "empty.sqlite3"
    path.touch()
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        IsolatedRepricerActivity(engine, enabled=True, scope="isolated_test", test_database_path=path)
        assert path.read_bytes() == b""
    finally:
        engine.dispose()
