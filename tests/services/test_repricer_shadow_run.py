from datetime import datetime, timezone
from decimal import Decimal

import pytest

from services import repricer_run
from services.inventory_jobs import running_job
from services.repricer_log import COMPLETED, FAILED, SKIPPED, RepricerLog, RunRecord
from services.repricer_run import DAILY_REQUEST_CAP, run_repricer
from services.stockx_selling import StockxReadError
from tests.services.test_repricer_run import FakeReader, FakeRepository, linked, payout
from tests.services.test_repricer_target import listing, market
from tests.services.test_stockx_order_sheet_sync import FakeSheet


NOW = datetime(2026, 10, 14, 13, 0, tzinfo=timezone.utc)


class FakeLink:
    def __init__(self, error=None):
        self.calls, self.error, self.lock_holder = [], error, None

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        self.lock_holder = running_job()
        if self.error:
            raise self.error
        return "linked"


def sheet(*ids, min_ask_column=True):
    """A Sheet with these units (default: the three from setup_run)."""
    ids = ids or ("INV-000001", "INV-000002", "INV-000003")
    header = ["Inventory ID", "Min Ask"] if min_ask_column else ["Inventory ID"]
    return FakeSheet([header, *([inventory_id, ""][: len(header)] for inventory_id in ids)])


def setup_run(tmp_path, *, flagged_ask="200", payouts=None):
    """A leader that would lower (A), a not-leader (B) and a $21 drop that is flagged (F)."""
    listings = [listing("A", "150"), listing("B", "160"), listing("F", flagged_ask, variant="V3")]
    units = [linked("INV-000001", "A"), linked("INV-000002", "B", cost="90.00"), linked("INV-000003", "F")]
    data = {**market(standard=("139", "140")), **market(standard=("179", "180"), variant="V3")}
    reader = FakeReader(listings, data, payouts=payouts or {"A": payout("127.50")})
    return reader, FakeRepository(units), RepricerLog(tmp_path / "inventory.db")


def test_a_shadow_run_links_first_logs_every_decision_and_writes_min_ask(tmp_path):
    reader, repository, log = setup_run(tmp_path)
    link, target_sheet = FakeLink(), sheet("INV-000001", "INV-000002", "INV-000003", "INV-000099")

    result = run_repricer(
        "manual", reader=reader, repository=repository, sheet=target_sheet, log=log, link=link, now=NOW,
    )

    assert result.status == COMPLETED and result.links == "linked"
    (call,) = link.calls
    assert call["apply"] is True and call["repository"] is repository and call["sheet"] is target_sheet
    assert call["reader"]._reader is reader
    assert link.lock_holder == "the repricer"
    saved = log.last_run()
    assert (saved.run_id, saved.trigger, saved.utc_day, saved.status) == (result.run_id, "manual", "2026-10-14", COMPLETED)
    assert saved.requests_made == result.requests_made == reader.requests_made
    rows = {row["listing_id"]: row for row in log.decisions(result.run_id)}
    assert rows["A"]["action"] == "would_lower" and rows["A"]["proposed"] == Decimal("139.00")
    assert rows["A"]["payout_check"] == "match" and rows["A"]["stockx_payout"] == Decimal("127.50")
    assert rows["A"]["floor"] == Decimal("50.00") and rows["A"]["floor_kind"] == "cost"
    assert rows["B"]["reason"] == "not_leader"
    assert rows["F"]["reason"] == "daily_limit" and rows["F"]["flagged"]
    assert [flag["listing_id"] for flag in result.new_flags] == ["F"]
    # Min Ask by inventory ID; a row with no listing is left alone.
    assert target_sheet.rows[1][1] == "65" and target_sheet.rows[2][1] == "108" and target_sheet.rows[4][1] == ""
    assert result.min_ask_sheet.cells_written == 3


def test_a_flag_is_new_only_when_it_changed_since_the_last_completed_run(tmp_path):
    reader, repository, log = setup_run(tmp_path)
    run_repricer(reader=reader, repository=repository, sheet=sheet(), log=log, link=FakeLink(), now=NOW)

    reader, repository, _ = setup_run(tmp_path)
    again = run_repricer(reader=reader, repository=repository, sheet=sheet(), log=log, link=FakeLink(), now=NOW)
    assert again.new_flags == []

    reader, repository, _ = setup_run(tmp_path, flagged_ask="205")
    changed = run_repricer(reader=reader, repository=repository, sheet=sheet(), log=log, link=FakeLink(), now=NOW)
    assert [flag["listing_id"] for flag in changed.new_flags] == ["F"]


def test_a_stopped_repricer_skips_the_run_without_reading_stockx(tmp_path):
    reader, repository, log = setup_run(tmp_path)
    log.set_enabled(False, "operator")
    link = FakeLink()

    result = run_repricer(reader=reader, repository=repository, sheet=sheet(), log=log, link=link, now=NOW)

    assert result.status == SKIPPED and "`resume repricer in Operations`" in result.note
    assert reader.requests_made == 0 and link.calls == []
    assert log.last_run().status == SKIPPED


def test_the_daily_budget_skips_a_run_once_used_and_limits_the_next_reader(tmp_path, monkeypatch):
    log = RepricerLog(tmp_path / "inventory.db")
    started = NOW.isoformat()
    log.save_run(RunRecord("x", "schedule", "2026-10-14", started, started, COMPLETED, DAILY_REQUEST_CAP - 150, None))
    budgets = []

    class CapturingReader(FakeReader):
        def __init__(self, max_requests):
            budgets.append(max_requests)
            super().__init__([], {})

    monkeypatch.setattr(repricer_run, "StockxSellingReader", CapturingReader)
    run_repricer(repository=FakeRepository([]), sheet=sheet(), log=log, link=FakeLink(), now=NOW)
    assert budgets == [150]

    log.save_run(RunRecord("y", "schedule", "2026-10-14", started, started, COMPLETED, 150, None))
    used_up = run_repricer(repository=FakeRepository([]), sheet=sheet(), log=log, link=FakeLink(), now=NOW)
    assert used_up.status == SKIPPED and "budget" in used_up.note
    assert budgets == [150]


def test_a_failed_link_step_is_reported_and_the_run_still_decides(tmp_path):
    reader, repository, log = setup_run(tmp_path)

    result = run_repricer(
        reader=reader, repository=repository, sheet=sheet(), log=log,
        link=FakeLink(RuntimeError("Sheets API 503")), now=NOW,
    )

    assert result.status == COMPLETED and result.link_error == "Sheets API 503"
    assert log.last_run().note == "linking failed: Sheets API 503"
    assert len(log.decisions(result.run_id)) == 3


def test_a_run_that_cannot_read_listings_is_logged_as_failed_with_its_requests(tmp_path):
    _, repository, log = setup_run(tmp_path)

    class BrokenReader(FakeReader):
        def active_listings(self):
            self._count()
            raise StockxReadError("GET /selling/listings returned 500")

    reader = BrokenReader([], {})
    result = run_repricer(reader=reader, repository=repository, sheet=sheet(), log=log, link=FakeLink(), now=NOW)

    assert result.status == FAILED and "returned 500" in result.note
    saved = log.last_run()
    assert saved.status == FAILED and saved.requests_made == 1
    assert log.decisions(saved.run_id) == []


def test_a_missing_min_ask_column_is_reported_not_an_error(tmp_path):
    reader, repository, log = setup_run(tmp_path)

    result = run_repricer(
        reader=reader, repository=repository, sheet=sheet("INV-000001", min_ask_column=False),
        log=log, link=FakeLink(), now=NOW,
    )

    assert result.status == COMPLETED
    assert result.min_ask_sheet.missing_columns == ["Min Ask"]



def test_min_ask_cells_with_no_current_minimum_are_blanked(tmp_path):
    reader, repository, log = setup_run(tmp_path)
    # INV-000004 sold since the last run: its old Min Ask must not stay behind.
    repository.units.append(linked("INV-000004", None))
    target_sheet = FakeSheet([["Inventory ID", "Min Ask"], ["INV-000001", "70"], ["INV-000004", "61"], ["", "5"]])

    result = run_repricer(reader=reader, repository=repository, sheet=target_sheet, log=log, link=FakeLink(), now=NOW)

    assert target_sheet.rows[1][1] == "65"
    assert target_sheet.rows[2][1] == ""
    # A row with no inventory ID is not the bot's; it is left alone.
    assert target_sheet.rows[3][1] == "5"
    assert result.min_ask_sheet.not_in_sheet == []


def test_a_failure_after_stockx_was_read_is_logged_with_its_requests(tmp_path):
    reader, repository, log = setup_run(tmp_path)

    def broken_decisions(run_id):
        raise RuntimeError("database is locked")

    log.decisions = broken_decisions
    log.save_run(RunRecord("old", "schedule", "2026-10-13", "2026-10-13T13:00:00+00:00", None, COMPLETED, 0, None))
    result = run_repricer(reader=reader, repository=repository, sheet=sheet(), log=log, link=FakeLink(), now=NOW)

    assert result.status == FAILED and "database is locked" in result.note
    saved = log.last_run()
    assert saved.status == FAILED and saved.requests_made == reader.requests_made > 0


def test_a_run_that_cannot_even_be_logged_says_how_many_requests_it_used(tmp_path):
    reader, repository, log = setup_run(tmp_path)

    def broken_save(run, decisions=()):
        raise RuntimeError("disk full")

    log.save_run = broken_save
    with pytest.raises(RuntimeError, match="could not be logged .*StockX requests were used"):
        run_repricer(reader=reader, repository=repository, sheet=sheet(), log=log, link=FakeLink(), now=NOW)


def test_the_switch_and_budget_are_read_while_holding_the_lock(tmp_path):
    reader, repository, log = setup_run(tmp_path)
    seen = []
    switch, requests_on = log.switch, log.requests_on
    log.switch = lambda: seen.append(("switch", running_job())) or switch()
    log.requests_on = lambda day: seen.append(("budget", running_job())) or requests_on(day)

    run_repricer(reader=reader, repository=repository, sheet=sheet(), log=log, link=FakeLink(), now=NOW)

    assert seen[:2] == [("switch", "the repricer"), ("budget", "the repricer")]


def test_linking_and_deciding_share_one_read_of_the_listings(tmp_path):
    reader, repository, log = setup_run(tmp_path)
    reads = []
    original = reader.active_listings
    reader.active_listings = lambda: reads.append(1) or original()

    class ReadingLink(FakeLink):
        def __call__(self, **kwargs):
            kwargs["reader"].active_listings()
            return super().__call__(**kwargs)

    result = run_repricer(reader=reader, repository=repository, sheet=sheet(), log=log, link=ReadingLink(), now=NOW)

    assert result.status == COMPLETED and len(reads) == 1


def test_a_preview_is_logged_for_its_requests_and_limited_by_the_budget(tmp_path, monkeypatch):
    from services.repricer_log import PREVIEW
    from services.repricer_run import BudgetUsedUp, preview_repricer

    log = RepricerLog(tmp_path / "inventory.db")
    started = NOW.isoformat()
    log.save_run(RunRecord("x", "schedule", "2026-10-14", started, started, COMPLETED, DAILY_REQUEST_CAP - 40, None))
    budgets = []

    class CapturingReader(FakeReader):
        def __init__(self, max_requests):
            budgets.append(max_requests)
            super().__init__([], {})

    monkeypatch.setattr(repricer_run, "StockxSellingReader", CapturingReader)
    preview_repricer(repository=FakeRepository([]), log=log, sheet=sheet(), now=NOW)

    assert budgets == [40]
    assert log.requests_on("2026-10-14") == DAILY_REQUEST_CAP - 40 + 1
    preview_row = log.last_run((PREVIEW,))
    assert preview_row.requests_made == 1 and log.decisions(preview_row.run_id) == []

    log.save_run(RunRecord("y", "schedule", "2026-10-14", started, started, COMPLETED, 39, None))
    with pytest.raises(BudgetUsedUp):
        preview_repricer(repository=FakeRepository([]), log=log, sheet=sheet(), now=NOW)


def test_a_stop_during_the_run_skips_the_min_ask_write(tmp_path):
    reader, repository, log = setup_run(tmp_path)
    target_sheet = sheet()

    class StoppingLink(FakeLink):
        def __call__(self, **kwargs):
            log.set_enabled(False, "operator")
            return super().__call__(**kwargs)

    result = run_repricer(reader=reader, repository=repository, sheet=target_sheet, log=log, link=StoppingLink(), now=NOW)

    assert result.status == COMPLETED and result.min_ask_sheet is None
    assert result.min_ask_skipped == "the repricer was stopped during the run"
    assert target_sheet.batch_updates == []


def test_a_preview_waits_for_a_run_and_gives_up_after_the_wait(monkeypatch):
    from services.repricer_run import RepricerBusy, one_repricer_job

    monkeypatch.setattr(repricer_run, "REPRICER_WAIT_SECONDS", 0.01)
    with one_repricer_job():
        with pytest.raises(RepricerBusy):
            with one_repricer_job():
                pass
