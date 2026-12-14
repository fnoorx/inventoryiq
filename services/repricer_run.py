"""Repricer runs: read-only previews and scheduled shadow or guarded live runs.

Both read the seller's active StockX listings, the unit linked to each one (by
StockX Listing ID; Sold units never count) and the market data for each size,
then run the repricer's decisions. A listing about to lower has its StockX
payout read for the fee check. Only a scheduled AWS standalone run explicitly
enabled for live mode can change a price.

``preview_repricer`` (``repricer preview``) changes no inventory, Sheet or
price; it logs one row with the StockX requests it used (they count toward the
daily cap) and is limited by what is left of it.

``run_repricer`` (09:00 and 21:00 Toronto, or ``repricer run``) defaults to a
shadow run. Under the inventory lock it reads the switch and today's budget (skipped
when stopped or used up), links new listings first (the same step as the daily
sync), decides every listing, saves the run and every decision in one
transaction, then rewrites the Sheet's Min Ask column: each linked pair with an
active listing gets its minimum ask, every other row is blanked. Shadow mode
means no price changes; these link and Sheet writes are not prices. A run that
fails after reading StockX is still logged with the requests it used. The
active listings are read once per run and shared by linking and deciding.
The guarded live phase rechecks each proposed decrease before one StockX PATCH.

Only a pair that can be sold is priced: status Pending, Inventory or Consigned
and exactly one Sheet row. A live listing linked to another unit (Sold, On Hold,
Personal) holds and is flagged; one whose unit has no Sheet row (or several)
holds. Previews and runs never overlap, so two can't spend the same budget.
The switch is read again right before the Min Ask write.

A market data read that fails holds that size and is reported. Running out of
the request budget stops the run; nothing is decided.
"""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
import threading

from services.inventory_jobs import exclusive
from services.inventory_repository import InventoryRepository, InventoryUnit, is_valid_inventory_id
from services.inventory_service import sheet_value
from services.repricer_fees import PayoutCheck, check_listing_payout, fee_settings_text, floor_for, payout_for_ask
from services.repricer_log import (
    COMPLETED,
    FAILED,
    PREVIEW,
    SKIPPED,
    RepricerLog,
    RunRecord,
    new_run_id,
    utc_now,
)
from services.repricer_target import HOLD, TargetDecision, decide_action, decide_targets, needs_payout_check
from services.sheet_unit_writer import SheetWriteResult, write_unit_fields
from services.sheets import get_inventory_sheet, resolve_sheet_columns
from services.stockx_listing_link import LINKABLE_STATUSES, ListingLinkResult, link_stockx_listings
from services.stockx_selling import (
    Listing,
    StockxBudgetExceeded,
    StockxReadError,
    StockxSellingReader,
    VariantMarketData,
)


# Listing pages + one market read per size + one payout read per lowering listing.
REPRICER_REQUEST_BUDGET = 2000
# The repricer's share of StockX's daily quota (25,000); the rest is left for
# the sold-item sync and other features. Counted per UTC day.
DAILY_REQUEST_CAP = 5000
PRICED_TYPES = ("STANDARD", "FLEX")
SCHEDULE = "schedule"
MANUAL = "manual"
# Holds for listings whose linked unit can't be priced.
UNIT_NOT_AVAILABLE = "unit_not_available"
NOT_IN_SHEET = "not_in_sheet"
IDENTITY_HOLD = "identity_hold"
# A preview or run waiting longer than this for another one gives up.
REPRICER_WAIT_SECONDS = 15 * 60

_repricer_lock = threading.Lock()


class RepricerBusy(RuntimeError):
    """Another repricer preview or run is still going."""


@contextmanager
def one_repricer_job():
    """Previews and runs one at a time, so two never spend the same budget."""
    if not _repricer_lock.acquire(timeout=REPRICER_WAIT_SECONDS):
        raise RepricerBusy("another repricer preview or run is still going; try again shortly")
    try:
        yield
    finally:
        _repricer_lock.release()


@dataclass
class RepricerPreview:
    decisions: list[TargetDecision] = field(default_factory=list)
    listings: dict[str, Listing] = field(default_factory=dict)
    units_by_listing: dict[str, InventoryUnit] = field(default_factory=dict)
    payout_checks: dict[str, PayoutCheck] = field(default_factory=dict)
    # "product/variant: error" for sizes whose market data could not be read.
    market_errors: list[str] = field(default_factory=list)
    payout_errors: list[str] = field(default_factory=list)
    requests_made: int = 0

    def records(self) -> list[dict]:
        """Every decision with its inputs, as saved in the decision log."""
        return [
            decision_record(
                decision,
                self.listings.get(decision.listing_id),
                self.units_by_listing.get(decision.listing_id),
                self.payout_checks.get(decision.listing_id),
            )
            for decision in self.decisions
        ]


@dataclass
class RepricerRunResult:
    run_id: str
    trigger: str
    status: str
    started_at: str
    note: str | None = None
    preview: RepricerPreview | None = None
    links: ListingLinkResult | None = None
    link_error: str | None = None
    # Flagged decisions that are new or changed since the last completed run.
    new_flags: list[dict] = field(default_factory=list)
    min_ask_sheet: SheetWriteResult | None = None
    # Why the Min Ask column was not written (e.g. stopped during the run).
    min_ask_skipped: str | None = None
    requests_made: int = 0
    requests_today: int = 0
    live_outcomes: list = field(default_factory=list)
    live_skipped: str | None = None
    live_mode: bool = False


class BudgetUsedUp(RuntimeError):
    """Today's StockX budget for the repricer is used."""


class OneListingRead:
    """A reader that fetches the active listings once; linking and deciding share them."""

    def __init__(self, reader):
        self._reader = reader
        self._listings = None

    def active_listings(self):
        if self._listings is None:
            self._listings = self._reader.active_listings()
        return list(self._listings)

    def __getattr__(self, name):
        return getattr(self._reader, name)


def preview_repricer(
    *,
    reader: StockxSellingReader | None = None,
    repository: InventoryRepository | None = None,
    database_path: str | Path | None = None,
    log: RepricerLog | None = None,
    sheet=None,
    now: datetime | None = None,
) -> RepricerPreview:
    """Decide every listing; change nothing. Logged only for its StockX requests
    (a caller-supplied reader without a log is not logged). The Sheet is only read."""
    repository = repository or InventoryRepository(database_path)
    live = reader is None
    if log is None and live:
        log = RepricerLog(database_path)
    with one_repricer_job():
        started = now or utc_now()
        utc_day = started.date().isoformat()
        if live:
            left = DAILY_REQUEST_CAP - log.requests_on(utc_day)
            if left <= 0:
                raise BudgetUsedUp(f"today's StockX budget ({DAILY_REQUEST_CAP} requests) is used up")
            reader = StockxSellingReader(max_requests=min(REPRICER_REQUEST_BUDGET, left))
            sheet = sheet or get_inventory_sheet()
        try:
            rows = sheet_id_counts(sheet.get_all_values()) if sheet is not None else None
            return decide_listings(reader, repository, rows)
        finally:
            if log is not None:
                log.save_run(RunRecord(
                    new_run_id(), "manual", utc_day, started.isoformat(), utc_now().isoformat(),
                    PREVIEW, reader.requests_made, None,
                ))


def sheet_id_counts(rows: list[list]) -> Counter:
    """How many Sheet rows hold each inventory ID."""
    column = resolve_sheet_columns(rows[0] if rows else [], required=("inventory_id",))["inventory_id"]
    return Counter(
        value
        for row in rows[1:]
        if is_valid_inventory_id(value := sheet_value(row, column).upper())
    )


def decide_listings(
    reader: StockxSellingReader,
    repository: InventoryRepository,
    sheet_rows: Counter | None = None,
) -> RepricerPreview:
    """``sheet_rows``: Sheet rows per inventory ID; None skips the Sheet check."""
    result = RepricerPreview()

    listings = reader.active_listings()
    result.listings = {listing.listing_id: listing for listing in listings}
    linked = {unit.stockx_listing_id: unit for unit in repository.list_units() if unit.stockx_listing_id}
    unavailable: dict[str, tuple[str, str, InventoryUnit]] = {}
    for listing_id, unit in linked.items():
        if unit.identity_hold:
            unavailable[listing_id] = (IDENTITY_HOLD, unit.identity_hold, unit)
        elif set(unit.pending_sheet_fields) & {"__delete__", "__restore__"}:
            unavailable[listing_id] = (UNIT_NOT_AVAILABLE, "Delete/Restore mirror needs review.", unit)
        elif unit.status.strip().lower() not in LINKABLE_STATUSES:
            unavailable[listing_id] = (
                UNIT_NOT_AVAILABLE, f"live listing on {unit.inventory_id}, which is {unit.status}", unit,
            )
        elif sheet_rows is not None and sheet_rows.get(unit.inventory_id, 0) != 1:
            count = sheet_rows.get(unit.inventory_id, 0)
            detail = "no Sheet row" if count == 0 else f"on {count} Sheet rows"
            unavailable[listing_id] = (NOT_IN_SHEET, f"{unit.inventory_id} has {detail}", unit)
    # A listing whose unit can't be priced still counts as one of the seller's
    # asks (decide_targets sees it), but it never gets a unit, so it never moves.
    result.units_by_listing = units_by_listing = {
        listing_id: unit for listing_id, unit in linked.items() if listing_id not in unavailable
    }

    market: dict[tuple[str, str], VariantMarketData] = {}
    sizes = {
        (listing.product_id, listing.variant_id)
        for listing in listings
        if listing.inventory_type in PRICED_TYPES and listing.product_id and listing.variant_id
    }
    for product_id, variant_id in sorted(sizes):
        try:
            market[(product_id, variant_id)] = reader.market_data(product_id, variant_id)
        except StockxBudgetExceeded:
            raise
        except StockxReadError as exc:
            result.market_errors.append(f"{product_id}/{variant_id}: {exc}")

    for decision in decide_targets(listings, units_by_listing, market):
        check = None
        if needs_payout_check(decision):
            listing = result.listings[decision.listing_id]
            try:
                payout = reader.listing_payout(decision.listing_id)
            except StockxBudgetExceeded:
                raise
            except StockxReadError as exc:
                # Unread payout: decide_action holds it (payout_not_checked).
                result.payout_errors.append(f"{decision.listing_id}: {exc}")
            else:
                check = check_listing_payout(decision.current_ask, listing.inventory_type, payout)
                result.payout_checks[decision.listing_id] = check
        decision = decide_action(decision, check)
        if decision.listing_id in unavailable:
            reason, detail, unit = unavailable[decision.listing_id]
            decision = replace(
                decision, action=HOLD, reason=reason, detail=detail, inventory_id=unit.inventory_id,
                proposed=None, flagged=reason in (UNIT_NOT_AVAILABLE, IDENTITY_HOLD),
            )
        result.decisions.append(decision)

    result.requests_made = reader.requests_made
    return result


def run_repricer(
    trigger: str = SCHEDULE,
    *,
    reader: StockxSellingReader | None = None,
    repository: InventoryRepository | None = None,
    sheet=None,
    log: RepricerLog | None = None,
    database_path: str | Path | None = None,
    link=link_stockx_listings,
    now: datetime | None = None,
    live: bool = False,
    write_gate=None,
) -> RepricerRunResult:
    """``write_gate``: optional callable returning why writes must stop (None to
    go ahead). App-owned schedules provide their reviewed write gate;
    other callers retain the persistent operator switch."""
    if live:
        import os
        if trigger != SCHEDULE or os.getenv("INVENTORYIQ_RUNTIME") != "standalone" or os.getenv("CREDENTIALS_BACKEND") != "aws":
            raise ValueError("Live repricing requires the scheduled AWS standalone run.")
    log = log or RepricerLog(database_path)
    result = RepricerRunResult(new_run_id(), trigger, SKIPPED, "")
    result.live_mode = live
    used = 0
    gate = write_gate if write_gate is not None else (lambda: stop_reason(log))

    def save(status: str, note: str | None = None, records: list[dict] = ()) -> RepricerRunResult:
        result.status, result.note = status, note
        log.save_run(
            RunRecord(
                result.run_id, trigger, utc_day, result.started_at, utc_now().isoformat(),
                status, result.requests_made, note,
                mode="live" if live else "shadow",
            ),
            records,
        )
        result.requests_today = used + result.requests_made
        return result

    # The switch and budget are read once the locks are held, so a run that waited
    # behind another one sees a stop, and the other run's requests, in time.
    with exclusive("the repricer"), one_repricer_job():
        started = now or utc_now()
        utc_day = started.date().isoformat()
        result.started_at = started.isoformat()
        if write_gate is None:
            switch = log.switch()
            blocked = None if switch.enabled else (
                switch.error or "the repricer is stopped; `resume repricer in Operations` turns it on")
        else:
            blocked = write_gate()
        used = log.requests_on(utc_day)
        if blocked is not None:
            return save(SKIPPED, blocked)
        left = DAILY_REQUEST_CAP - used
        if left <= 0:
            return save(SKIPPED, f"today's StockX budget ({DAILY_REQUEST_CAP} requests) is used up")

        repository = repository or InventoryRepository(database_path)
        reader = OneListingRead(reader or StockxSellingReader(max_requests=min(REPRICER_REQUEST_BUDGET, left)))
        try:
            sheet = sheet or get_inventory_sheet()
            try:
                # Link listings made since the daily sync before deciding.
                result.links = link(
                    apply=True, reader=reader, repository=repository, sheet=sheet,
                    may_write=gate,
                )
            except StockxBudgetExceeded:
                raise
            except Exception as exc:
                # Decisions only read; a listing left unlinked is held (no_linked_unit).
                result.link_error = str(exc)
            preview = decide_listings(reader, repository, sheet_id_counts(sheet.get_all_values()))
            result.preview = preview
            result.requests_made = reader.requests_made
            records = preview.records()
            previous = log.last_run((COMPLETED,))
            result.new_flags = new_flags(records, log.decisions(previous.run_id) if previous else [])
            save(COMPLETED, result.link_error and f"linking failed: {result.link_error}", records)
        except Exception as exc:
            result.preview = None
            result.new_flags = []
            result.requests_made = reader.requests_made
            try:
                return save(FAILED, f"nothing was decided: {exc}")
            except Exception as log_exc:
                raise RuntimeError(
                    f"the run failed ({exc}) and could not be logged ({log_exc}); "
                    f"{result.requests_made} StockX requests were used"
                ) from exc
        # The Sheet write is the run's last write: honour a stop made during the run.
        result.min_ask_skipped = gate()
        if result.min_ask_skipped is None:
            result.min_ask_sheet = write_min_asks(sheet, records, repository)
        if live:
            write = result.min_ask_sheet
            if result.link_error or result.min_ask_skipped or write is None or (
                write.error or write.duplicate_rows or write.moved or write.overwritten or write.missing_columns
            ):
                result.live_skipped = "Linking, the repricer switch, or the Min Ask Sheet check was incomplete."
            else:
                from services.repricer_live import apply_live_prices
                try:
                    apply_live_prices(
                        run_id=result.run_id, preview=preview, reader=reader,
                        repository=repository, sheet=sheet, log=log,
                        should_stop=gate,
                        outcomes=result.live_outcomes,
                    )
                except Exception:
                    result.live_skipped = "Live price verification stopped; inspect the recorded attempts."
            result.requests_made = reader.requests_made
            log.update_request_count(result.run_id, result.requests_made)
            result.requests_today = used + result.requests_made
    return result


def stop_reason(log: RepricerLog) -> str | None:
    """Why the run must not write now, read fresh from the switch; None to go ahead."""
    switch = log.switch()
    if switch.enabled:
        return None
    return switch.error or "the repricer was stopped during the run"


def decision_record(
    decision: TargetDecision,
    listing: Listing | None,
    unit: InventoryUnit | None,
    check: PayoutCheck | None,
) -> dict:
    floor = floor_for(unit) if unit is not None else None
    inventory_type = listing.inventory_type if listing else None
    proposed_payout = (
        payout_for_ask(decision.proposed, inventory_type) if decision.proposed is not None and inventory_type else None
    )
    return {
        "listing_id": decision.listing_id,
        "inventory_id": decision.inventory_id,
        "inventory_type": listing.inventory_type if listing else None,
        "style_code": listing.style_code if listing else None,
        "size": listing.size if listing else None,
        "product_name": listing.product_name if listing else None,
        "current_ask": decision.current_ask,
        "beat_us": decision.beat_us,
        "lowest_ask": decision.lowest_ask,
        "highest_bid": decision.highest_bid,
        "my_lowest_ask": decision.my_lowest_ask,
        "floor": floor.amount if floor else None,
        "floor_kind": None if floor is None or floor.amount is None else ("override" if floor.is_override else "cost"),
        "total_cost": unit.total_cost if unit is not None else None,
        "min_ask": decision.min_ask,
        "target": decision.target,
        "proposed": decision.proposed,
        "payout_check": check.status if check else None,
        "stockx_payout": check.stockx if check else None,
        "formula_payout": check.formula if check else None,
        "proposed_payout": proposed_payout,
        "fee_settings": fee_settings_text(inventory_type) if inventory_type else None,
        "action": decision.action,
        "reason": decision.reason,
        "detail": decision.detail,
        "flagged": decision.flagged,
    }


def new_flags(records: list[dict], previous: list[dict]) -> list[dict]:
    """Flagged decisions that the last completed run didn't flag the same way."""

    def same(record: dict, before: dict) -> bool:
        return (
            before["flagged"]
            and before["reason"] == record["reason"]
            and amounts_equal(before["current_ask"], record["current_ask"])
            and amounts_equal(before["proposed"], record["proposed"])
        )

    before = {row["listing_id"]: row for row in previous}
    return [
        record for record in records
        if record["flagged"] and not (record["listing_id"] in before and same(record, before[record["listing_id"]]))
    ]


def amounts_equal(first, second) -> bool:
    if first is None or second is None:
        return first is None and second is None
    return round(first, 2) == round(second, 2)


def write_min_asks(sheet, records: list[dict], repository: InventoryRepository) -> SheetWriteResult:
    """Rewrite the Min Ask column by inventory ID: each linked pair with an active
    listing gets its minimum ask; every other unit's cell is blanked, so no stale
    minimum stays behind. Cells already showing the value are left alone."""
    try:
        units = repository.list_units()
        held = {unit.inventory_id for unit in units if unit.identity_hold
                or unit.status.strip().lower() == "deleted"
                or set(unit.pending_sheet_fields) & {"__delete__", "__restore__"}}
        values = {
            unit.inventory_id: {"min_ask": None} for unit in units if unit.inventory_id not in held
        }
        del units
        for record in records:
            if record["inventory_id"] and record["min_ask"] is not None and record["inventory_id"] not in held:
                values[record["inventory_id"]] = {"min_ask": record["min_ask"]}
        written = write_unit_fields(sheet, values, skip_unchanged=True)
    except Exception as exc:
        return SheetWriteResult(error=str(exc))
    # Units without a Sheet row (if any) are reported by reconcile, not here.
    written.not_in_sheet = []
    return written
