"""Durable producer recordings use existing domain results and synthetic DBs."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select

from mobile_app.activity import ActivityBrowser
from mobile_app.job_activity import IsolatedJobActivity
from services.database_tables import activity_events, app_job_runs, metadata
from services.daily_sync import DailySyncResult, STEPS
from services.inventory_reconcile import ReconcileResult
from services.inventory_service import InventoryBackfillResult
from services.repricer_run import RepricerPreview, RepricerRunResult
from services.sheet_unit_writer import SheetWriteResult
from services.stockx_listing_link import ListingLinkResult
from services.stockx_order_sheet_sync import StockxOrderSyncResult


NOW = datetime(2026, 11, 14, 12, tzinfo=timezone.utc)
PRIVATE = "customer@example.com token=secret https://provider/private?signature=secret"


@pytest.fixture
def storage(tmp_path):
    path = tmp_path / "test-activity.sqlite3"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    metadata.create_all(engine)
    try:
        yield engine, path
    finally:
        engine.dispose()


def recorder(storage):
    engine, path = storage
    return IsolatedJobActivity(engine, scope="isolated_test", test_database_path=path)


def record(writer, name, result):
    when = NOW.isoformat() if name == "stockx_orders" else NOW.date().isoformat()
    return writer.record_result(slot_id=f"{name}:{when}", result=result,
                                started_at=NOW, finished_at=NOW + timedelta(minutes=1))


def daily():
    return DailySyncResult(
        completed=list(STEPS), sheet_retry=SheetWriteResult(),
        backfill=InventoryBackfillResult(), reconcile_preview=ReconcileResult(),
        links=ListingLinkResult(applied=True),
    )


def shadow(status="completed", **kwargs):
    return RepricerRunResult("opaque-provider-run", "schedule", status, PRIVATE,
                             preview=RepricerPreview(), **kwargs)


def snapshots(engine):
    with engine.connect() as connection:
        return {table.name: [tuple(row) for row in connection.execute(select(table))]
                for table in metadata.sorted_tables}


def test_all_recurring_outcomes_survive_new_recorder_and_do_not_change_inventory(storage, monkeypatch):
    engine, _ = storage
    monkeypatch.setenv("DATABASE_URL", "postgresql://do-not-connect.invalid/production")
    before = snapshots(engine)
    writer = recorder(storage)
    for name, result in (
        ("inventory_daily", daily()), ("stockx_orders", StockxOrderSyncResult(sheet_retry=SheetWriteResult())),
        ("repricer_morning", shadow()), ("repricer_evening", shadow("skipped")),
    ):
        outcome = record(writer, name, result)
        assert record(recorder(storage), name, result) == outcome
    after = snapshots(engine)
    assert {key for key in before if before[key] != after[key]} == {"activity_events", "app_job_runs"}
    events = ActivityBrowser(engine).browse()["events"]
    assert len(events) == len(after["app_job_runs"]) == 4
    assert {event["status"] for event in events} == {"succeeded", "skipped"}
    assert "No inventory changes" in next(e["summary"] for e in events if e["kind"] == "inventory_daily")
    assert "No sales needed" in next(e["summary"] for e in events if e["kind"] == "stockx_orders")
    assert PRIVATE not in repr(after)
    assert "opaque-provider-run" not in repr(after)


def test_partial_order_result_is_actionable_without_customer_or_provider_payload(storage):
    result = StockxOrderSyncResult(
        updated=[SimpleNamespace(sheet_written=False, order_number=PRIVATE)],
        unmatched=[{"customer": PRIVATE}], missing_data=[{"provider_error": PRIVATE}],
    )
    record(recorder(storage), "stockx_orders", result)
    event = ActivityBrowser(storage[0]).browse()["events"][0]
    assert event["status"] == "needs_review" and event["severity"] == "warning"
    assert "Recorded sales: 1" in event["detail"]
    assert "Sales pending sheet update: 1" in event["detail"]
    assert PRIVATE not in repr(snapshots(storage[0]))


def test_daily_failure_and_unexpected_live_repricer_are_not_hidden(storage):
    result = daily()
    result.failed_step = result.error = PRIVATE
    writer = recorder(storage)
    assert record(writer, "inventory_daily", result).status == "failed"
    assert record(writer, "repricer_morning", shadow(live_mode=True)).status == "needs_review"
    assert PRIVATE not in repr(snapshots(storage[0]))


def test_raised_failure_records_generic_message_and_retries_exactly(storage):
    writer = recorder(storage)
    arguments = dict(slot_id="inventory_daily:2026-11-14", started_at=NOW, finished_at=NOW)
    outcome = writer.record_failure(**arguments)
    assert recorder(storage).record_failure(**arguments) == outcome
    events = ActivityBrowser(storage[0]).browse()["events"]
    assert len(events) == 1
    assert events[0]["status"] == "failed" and events[0]["severity"] == "error"
    assert "before retrying" in events[0]["summary"]
    assert outcome.error_type is None


def test_changed_retry_is_rejected_without_overwriting_original_event(storage):
    writer = recorder(storage)
    record(writer, "stockx_orders", StockxOrderSyncResult(sheet_retry=SheetWriteResult()))
    before = snapshots(storage[0])
    with pytest.raises(ValueError, match="conflicts"):
        record(writer, "stockx_orders", StockxOrderSyncResult(unmatched=[PRIVATE], sheet_retry=SheetWriteResult()))
    assert snapshots(storage[0]) == before


def test_activity_failure_keeps_unresolved_claim_and_retry_records_once(storage, monkeypatch):
    import services.app_job_runs as module
    original = module.record_activity

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic storage failure")

    monkeypatch.setattr(module, "record_activity", fail)
    with pytest.raises(RuntimeError, match="synthetic"):
        record(recorder(storage), "inventory_daily", daily())
    with storage[0].connect() as connection:
        assert connection.execute(select(app_job_runs)).mappings().one()["state"] == "started"
        assert connection.execute(select(activity_events)).first() is None
    monkeypatch.setattr(module, "record_activity", original)
    record(recorder(storage), "inventory_daily", daily())
    assert len(ActivityBrowser(storage[0]).browse()["events"]) == 1


@pytest.mark.parametrize("result", [None, object(), SimpleNamespace(updated=PRIVATE,
                           already_processed=[], missing_data=[], unmatched=[])])
def test_malformed_service_result_is_durable_review_without_raw_error(storage, result):
    assert record(recorder(storage), "stockx_orders", result).status == "needs_review"
    assert PRIVATE not in repr(snapshots(storage[0]))


@pytest.mark.parametrize("slot,start,finish", [
    (PRIVATE, NOW, NOW), ("inventory_daily:invalid", NOW, NOW),
    ("stockx_orders:2026-11-14T13:00:00", NOW, NOW),
    ("inventory_daily:2026-11-14", NOW.replace(tzinfo=None), NOW),
    ("inventory_daily:2026-11-14", NOW, NOW - timedelta(seconds=1)),
])
def test_bad_identity_or_time_leaves_no_claim(storage, slot, start, finish):
    before = snapshots(storage[0])
    with pytest.raises(ValueError):
        recorder(storage).record_result(slot_id=slot, result=daily(), started_at=start, finished_at=finish)
    assert snapshots(storage[0]) == before


def test_factory_rejects_implicit_production_and_mismatched_storage(storage, tmp_path):
    engine, path = storage
    for scope, declared in (("production", path), ("isolated_test", None),
                            ("isolated_test", tmp_path / "different.db")):
        with pytest.raises(ValueError):
            IsolatedJobActivity(engine, scope=scope, test_database_path=declared)
    memory = create_engine("sqlite:///:memory:")
    try:
        with pytest.raises(ValueError):
            IsolatedJobActivity(memory, scope="isolated_test", test_database_path=path)
    finally:
        memory.dispose()


def test_construction_does_not_initialize_schema_or_open_another_database(tmp_path):
    path = tmp_path / "empty-test.sqlite3"
    path.touch()
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        IsolatedJobActivity(engine, scope="isolated_test", test_database_path=path)
        assert path.read_bytes() == b""
    finally:
        engine.dispose()


def test_default_business_file_and_non_sqlite_engines_are_rejected(storage, monkeypatch):
    import mobile_app.job_activity as module
    engine, path = storage
    monkeypatch.setattr(module, "DEFAULT_SQLITE_PATH", path)
    with pytest.raises(ValueError, match="isolated test database"):
        recorder(storage)
    postgres = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    with pytest.raises(ValueError, match="isolated test database"):
        IsolatedJobActivity(postgres, scope="isolated_test", test_database_path=path)
