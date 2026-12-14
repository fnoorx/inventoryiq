"""The daily inventory sync: keeps the database, the Sheet and StockX in step.

Runs once a day (and on ``inventory sync``) under the inventory lock, in order:

1. Sheet updates: fields the bot changed that the Sheet has not received yet
   are written (database -> Sheet).
2. New rows: Sheet rows without an inventory ID get one and a database unit.
3. Sheet edits: reconcile copies edits into the database (Sheet -> database).
   If more than ``RECONCILE_UNIT_LIMIT`` units would change, nothing is saved
   and the preview is reported for a manual ``Sheet reconciliation``: a big diff
   is more likely a sort, paste or column accident than real edits.
4. StockX listings: new listings are linked to units (setting Consigned or
   Inventory) and the bot-owned StockX columns are repaired.

A step that raises stops the run; later steps are skipped and the failure is
reported. Field ownership: the person owns what they type in the Sheet; the
bot owns Order Number and StockX Listing ID, and sets Status when a sale or a
listing proves where a pair is.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from services.inventory_jobs import exclusive
from services.inventory_reconcile import ReconcileResult, reconcile_sheet_to_db
from services.inventory_repository import InventoryRepository
from services.inventory_service import InventoryBackfillResult, backfill_inventory_ids
from services.sheet_unit_writer import SheetWriteResult, flush_pending
from services.sheets import get_inventory_sheet
from services.stockx_listing_link import ListingLinkResult, link_stockx_listings

RECONCILE_UNIT_LIMIT = 20
STEPS = ("Sheet updates", "New rows", "Sheet edits", "StockX listings")


@dataclass
class DailySyncResult:
    sheet_retry: SheetWriteResult | None = None
    backfill: InventoryBackfillResult | None = None
    # The preview, and whether it was held back for being too large.
    reconcile_preview: ReconcileResult | None = None
    reconcile: ReconcileResult | None = None
    reconcile_held: bool = False
    links: ListingLinkResult | None = None
    completed: list[str] = field(default_factory=list)
    failed_step: str | None = None
    error: str | None = None


def run_daily_sync(
    *,
    sheet=None,
    repository: InventoryRepository | None = None,
    database_path: str | Path | None = None,
    listing_reader=None,
) -> DailySyncResult:
    result = DailySyncResult()
    with exclusive("the daily sync"):
        repository = repository or InventoryRepository(database_path)
        step = STEPS[0]
        try:
            sheet = sheet or get_inventory_sheet()
            result.sheet_retry = flush_pending(sheet, repository)
            result.completed.append(step)

            step = STEPS[1]
            result.backfill = backfill_inventory_ids(sheet=sheet, repository=repository)
            if result.backfill.misplaced_after_write:
                # Reconcile matches by ID: it would copy the wrong shoe onto the unit.
                ids = ", ".join(entry["inventory_id"] for entry in result.backfill.misplaced_after_write)
                raise RuntimeError(
                    f"a new ID landed on a different shoe ({ids}); reconcile and linking were skipped. "
                    "Fix those rows in the Sheet before running `Sheet reconciliation` or `inventory sync`"
                )
            result.completed.append(step)

            step = STEPS[2]
            preview = reconcile_sheet_to_db(sheet=sheet, repository=repository)
            result.reconcile_preview = preview
            if preview.changed_unit_count > RECONCILE_UNIT_LIMIT:
                result.reconcile_held = True
            elif preview.changes or preview.blocked or preview.unblocked:
                result.reconcile = reconcile_sheet_to_db(apply=True, sheet=sheet, repository=repository)
            result.completed.append(step)

            step = STEPS[3]
            result.links = link_stockx_listings(
                apply=True, sheet=sheet, repository=repository, reader=listing_reader
            )
            result.completed.append(step)
        except Exception as exc:
            result.failed_step = step
            result.error = str(exc) or type(exc).__name__
    return result
