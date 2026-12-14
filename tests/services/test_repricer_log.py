from datetime import datetime, timezone
from decimal import Decimal

from services.repricer_log import COMPLETED, FAILED, SKIPPED, RepricerLog, RunRecord


def run(run_id, day="2026-10-14", status=COMPLETED, requests=10, started="2026-10-14T13:00:00+00:00"):
    return RunRecord(run_id, "schedule", day, started, started, status, requests, None)


def record(listing_id, **values):
    base = {
        "listing_id": listing_id, "inventory_id": "INV-000001", "inventory_type": "STANDARD",
        "current_ask": Decimal("150"), "proposed": Decimal("139.004"), "action": "would_lower",
        "flagged": False,
    }
    return {**base, **values}


def test_the_switch_is_on_until_someone_stops_it(tmp_path):
    log = RepricerLog(tmp_path / "inventory.db")
    assert log.switch().enabled

    log.set_enabled(False, "operator", now=datetime(2026, 10, 14, 13, tzinfo=timezone.utc))
    stopped = log.switch()
    assert not stopped.enabled and stopped.changed_by == "operator"
    assert stopped.changed_at == "2026-10-14T13:00:00+00:00"

    log.set_enabled(True, "operator")
    assert log.switch().enabled


def test_a_switch_that_cannot_be_read_counts_as_stopped(tmp_path):
    log = RepricerLog(tmp_path / "inventory.db")

    class BrokenEngine:
        def connect(self):
            raise RuntimeError("database is locked")

    log.engine = BrokenEngine()
    switch = log.switch()
    assert not switch.enabled and "database is locked" in switch.error


def test_requests_are_counted_per_utc_day_including_failed_and_skipped_runs(tmp_path):
    log = RepricerLog(tmp_path / "inventory.db")
    log.save_run(run("a", requests=300))
    log.save_run(run("b", status=FAILED, requests=40))
    log.save_run(run("c", status=SKIPPED, requests=0))
    log.save_run(run("d", day="2026-10-13", requests=999))

    assert log.requests_on("2026-10-14") == 340
    assert log.requests_on("2026-10-15") == 0


def test_a_run_and_its_decisions_round_trip_with_money_in_cents(tmp_path):
    log = RepricerLog(tmp_path / "inventory.db")
    log.save_run(run("a"), [record("L1"), record("L2", action="hold", reason="not_leader", proposed=None)])

    rows = {row["listing_id"]: row for row in log.decisions("a")}
    assert rows["L1"]["proposed"] == Decimal("139.00") and rows["L1"]["current_ask"] == Decimal("150.00")
    assert rows["L2"]["reason"] == "not_leader" and rows["L2"]["proposed"] is None
    assert rows["L1"]["flagged"] is False


def test_last_run_can_be_limited_to_completed_runs(tmp_path):
    log = RepricerLog(tmp_path / "inventory.db")
    log.save_run(run("old", started="2026-10-14T13:00:00+00:00"))
    log.save_run(run("new", status=FAILED, started="2026-10-15T01:00:00+00:00"))

    assert log.last_run().run_id == "new"
    assert log.last_run((COMPLETED,)).run_id == "old"
    assert RepricerLog(tmp_path / "empty.db").last_run() is None
