import threading

import pytest

from services import daily_sync, inventory_jobs
from services.inventory_jobs import InventoryBusy, exclusive, one_at_a_time, running_job
from services.inventory_reconcile import ReconcileResult, RowChange
from services.inventory_service import InventoryBackfillResult
from services.sheet_unit_writer import SheetWriteResult
from services.stockx_listing_link import ListingLinkResult


def test_jobs_run_one_at_a_time_and_a_waiting_job_names_the_running_one():
    started, release = threading.Event(), threading.Event()

    def long_job():
        with exclusive("the daily sync"):
            started.set()
            release.wait(5)

    worker = threading.Thread(target=long_job)
    worker.start()
    started.wait(5)
    try:
        with pytest.raises(InventoryBusy, match="the daily sync is still running"):
            with exclusive("reconcile", wait_seconds=0.05):
                pass
    finally:
        release.set()
        worker.join()
    assert running_job() is None


def test_a_job_can_call_other_locked_jobs():
    @one_at_a_time("inner")
    def inner():
        return running_job()

    with exclusive("the daily sync"):
        assert inner() == "the daily sync"


def changes(count):
    result = ReconcileResult()
    result.changes = [RowChange(row=i + 2, inventory_id=f"INV-{i + 1:06d}", field="size", old_value="9", new_value="10")
                      for i in range(count)]
    return result


@pytest.fixture
def steps(monkeypatch):
    calls = []
    state = {"preview": changes(2), "fail": None}

    def step(name, value):
        def run(*args, **kwargs):
            calls.append((name, kwargs.get("apply", None)))
            if state["fail"] == name:
                raise RuntimeError(f"{name} broke")
            return value() if callable(value) else value
        return run

    monkeypatch.setattr(daily_sync, "flush_pending", step("flush", SheetWriteResult()))
    monkeypatch.setattr(daily_sync, "backfill_inventory_ids", step("backfill", InventoryBackfillResult()))
    monkeypatch.setattr(
        daily_sync, "reconcile_sheet_to_db",
        lambda **kwargs: (calls.append(("reconcile", kwargs.get("apply", False))), state["preview"])[1],
    )
    monkeypatch.setattr(daily_sync, "link_stockx_listings", step("links", ListingLinkResult(applied=True)))
    return calls, state


def run():
    return daily_sync.run_daily_sync(sheet=object(), repository=object())


def test_the_steps_run_in_order_and_small_edits_are_saved(steps):
    calls, _ = steps

    result = run()

    assert [name for name, _ in calls] == ["flush", "backfill", "reconcile", "reconcile", "links"]
    assert calls[2:4] == [("reconcile", False), ("reconcile", True)]
    assert result.completed == list(daily_sync.STEPS) and not result.reconcile_held


def test_more_than_twenty_units_of_edits_are_held_for_a_manual_apply(steps):
    calls, state = steps
    state["preview"] = changes(daily_sync.RECONCILE_UNIT_LIMIT + 1)

    result = run()

    assert result.reconcile_held and result.reconcile is None
    assert ("reconcile", True) not in calls
    assert result.links is not None  # linking still runs


def test_a_failed_step_skips_the_rest_and_says_where(steps):
    calls, state = steps
    state["fail"] = "backfill"

    result = run()

    assert (result.failed_step, result.error) == ("New rows", "backfill broke")
    assert [name for name, _ in calls] == ["flush", "backfill"]
    assert inventory_jobs.running_job() is None


def test_a_misplaced_new_id_stops_the_sync_before_reconcile_and_linking(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from services import daily_sync
    from services.inventory_repository import InventoryRepository
    from services.inventory_service import InventoryBackfillResult
    from services.sheet_unit_writer import SheetWriteResult

    misplaced = InventoryBackfillResult(misplaced_after_write=[{"row": 5, "inventory_id": "INV-000009"}])
    reconcile, link = Mock(), Mock()
    monkeypatch.setattr(daily_sync, "flush_pending", lambda sheet, repository: SheetWriteResult())
    monkeypatch.setattr(daily_sync, "backfill_inventory_ids", lambda **kwargs: misplaced)
    monkeypatch.setattr(daily_sync, "reconcile_sheet_to_db", reconcile)
    monkeypatch.setattr(daily_sync, "link_stockx_listings", link)

    result = daily_sync.run_daily_sync(sheet=object(), repository=InventoryRepository(tmp_path / "inventory.db"))

    assert result.failed_step == daily_sync.STEPS[1]
    assert "INV-000009" in result.error and "`Sheet reconciliation`" in result.error
    reconcile.assert_not_called()
    link.assert_not_called()
