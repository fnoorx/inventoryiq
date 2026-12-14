"""Link active StockX listings to inventory units (``listing link``).

A listing can link to a unit with status Pending, Inventory or Consigned that
has a Sheet row. It matches on style code and size, with the same format rules
as the sold-item sync (dashes ignored, 2XL = XXL, either half of a two-part
size). Listings and units that match each other form a group. A group links
only when every listing matches every unit and there are at least as many
units as listings. Each listing takes a unit of the status its type implies
first (Flex: Consigned, then Pending, then Inventory; Standard: Inventory,
then Pending, then Consigned), earliest purchase first, so the latest
purchases stay unlinked. Within each listing type and unit status, the highest
ask takes the highest floor. Linking sets the unit's status to match the
listing: Flex means the pair is at StockX (Consigned), Standard means it is at
home (Inventory). Everything else is held and reported for a manual
``listing link <listing ID> <inventory ID>``.

A unit whose saved listing is no longer active keeps its link while that
listing is sold (the sold-item sync will mark the unit) or unreadable. Any
other old listing (deleted, inactive) is unlinked and the unit can relink.
Changes are saved in the database first; the Sheet is written by inventory ID
afterwards, and the whole StockX Listing ID column is repaired on every apply.
A dry run writes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

from services.inventory_repository import (
    FieldChange,
    InventoryRepository,
    InventoryUnit,
    is_valid_inventory_id,
)
from services.inventory_service import parse_sheet_date, sheet_value
from services.repricer_fees import floor_for
from services.sheet_unit_writer import SheetWriteResult, flush_pending, repair_bot_columns
from services.sheets import get_inventory_sheet, resolve_sheet_columns
from services.stockx_history_link import (
    UNKNOWN_STYLE_CODES,
    connected_group,
    sizes_match,
    styles_match,
)
from services.stockx_selling import (
    ACTIVE_STATUS,
    FREE_LISTING_STATUSES,
    Listing,
    StockxReadError,
    StockxSellingReader,
    parse_listing,
)
from services.inventory_jobs import one_at_a_time


LINK_SOURCE = "stockx_listing"
MANUAL_LINK_SOURCE = "manual_listing_link"
# Active listings come 100 to a page; stale-link checks use one request each.
LISTING_REQUEST_BUDGET = 200
LINKABLE_STATUSES = {"pending", "inventory", "consigned"}
# Statuses each listing type takes, best first.
STATUS_PREFERENCE = {
    "FLEX": ("consigned", "pending", "inventory"),
    "STANDARD": ("inventory", "pending", "consigned"),
}
# The status a linked unit gets: where the pair physically is.
STATUS_FOR_TYPE = {"FLEX": "Consigned", "STANDARD": "Inventory"}
DEFAULT_PREFERENCE = ("consigned", "inventory", "pending")
# A sold listing moves to MATCHED, then COMPLETED.
SOLD_LISTING_STATUSES = {"MATCHED", "COMPLETED"}


@dataclass
class ListingLinkResult:
    applied: bool = False
    listings_read: int = 0
    linked: list[dict] = field(default_factory=list)
    already_linked: list[dict] = field(default_factory=list)
    # Live listings whose unit is Sold, On Hold or Personal: always an error.
    on_unavailable_units: list[dict] = field(default_factory=list)
    held: list[dict] = field(default_factory=list)
    unmatched: list[dict] = field(default_factory=list)
    # Units whose saved listing is no longer active.
    unlinked_stale: list[dict] = field(default_factory=list)
    awaiting_sale_sync: list[dict] = field(default_factory=list)
    stale_check_failed: list[dict] = field(default_factory=list)
    not_in_sheet: list[str] = field(default_factory=list)
    unlisted_units: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    sheet: SheetWriteResult | None = None
    sheet_repair: SheetWriteResult | None = None
    requests_made: int = 0
    # Why nothing was saved although apply was asked (the caller's may_write said no).
    writes_skipped: str | None = None


@dataclass
class ManualLinkResult:
    listing: dict
    inventory_id: str
    status: str
    applied: bool = False
    # The unit that held this listing before; it is unlinked.
    moved_from: str | None = None
    # The listing this unit held before; it is replaced.
    replaced_listing_id: str | None = None
    # The status the unit gets when the listing type implies another one.
    new_status: str | None = None
    sheet: SheetWriteResult | None = None


@one_at_a_time("listing link")
def link_stockx_listings(
    *,
    apply: bool = False,
    reader: StockxSellingReader | None = None,
    sheet=None,
    repository: InventoryRepository | None = None,
    database_path: str | Path | None = None,
    may_write=None,
) -> ListingLinkResult:
    """``may_write``: checked right before anything is saved; returning a reason
    (text) instead of None saves nothing (the repricer passes its on/off switch)."""
    repository = repository or InventoryRepository(database_path)
    reader = reader or StockxSellingReader(max_requests=LISTING_REQUEST_BUDGET)
    resolved_sheet = sheet or get_inventory_sheet()
    listings = reader.active_listings()
    active_ids = {listing.listing_id for listing in listings}
    units = {unit.inventory_id: unit for unit in repository.list_listing_candidates(active_ids)}
    sheet_ids = sheet_inventory_ids(resolved_sheet.get_all_values())
    old_statuses: dict[str, str | None] = {}
    for unit in units.values():
        old = unit.stockx_listing_id
        if old and old not in active_ids and old not in old_statuses and is_linkable(unit):
            try:
                old_statuses[old] = str(reader.listing(old).get("status") or "").strip().upper()
            except StockxReadError:
                # Unreadable: keep the link rather than guess what happened to it.
                old_statuses[old] = None

    result, changes_by_id = compute_listing_links(listings, units, sheet_ids, old_statuses)
    # Release the planning snapshot before reading the Sheet again for repairs.
    del units, sheet_ids
    result.requests_made = reader.requests_made

    if apply and may_write is not None:
        result.writes_skipped = may_write()
        if result.writes_skipped:
            return result
    if apply:
        applied, conflicts = repository.apply_field_changes(
            changes_by_id, source=LINK_SOURCE, mark_sheet_pending=True
        )
        result.conflicts = sorted(conflicts)
        result.linked = [entry for entry in result.linked if entry["inventory_id"] in applied]
        result.unlinked_stale = [
            entry for entry in result.unlinked_stale if entry["inventory_id"] in applied
        ]
        result.applied = True
        result.sheet = flush_pending(resolved_sheet, repository)
        result.sheet_repair = repair_bot_columns(resolved_sheet, repository)
    return result


def compute_listing_links(
    listings: list[Listing],
    units: dict[str, InventoryUnit],
    sheet_ids: set[str],
    old_statuses: dict[str, str | None],
) -> tuple[ListingLinkResult, dict[str, list[FieldChange]]]:
    """Decide links without reading or writing anything.

    ``old_statuses`` maps a saved listing ID that is no longer active to its
    StockX status, or None when it could not be read.
    """

    result = ListingLinkResult(listings_read=len(listings))
    changes_by_id: dict[str, list[FieldChange]] = {}
    by_listing_id = {unit.stockx_listing_id: unit for unit in units.values() if unit.stockx_listing_id}
    active_ids = {listing.listing_id for listing in listings}

    open_listings: dict[str, Listing] = {}
    for listing in listings:
        if listing.problems:
            result.unmatched.append({**listing_summary(listing), "reason": "; ".join(listing.problems)})
            continue
        unit = by_listing_id.get(listing.listing_id)
        if unit is not None:
            entry = {**listing_summary(listing), "inventory_id": unit.inventory_id, "status": unit.status}
            if unit.status.strip().lower() in LINKABLE_STATUSES:
                result.already_linked.append(entry)
            else:
                result.on_unavailable_units.append(entry)
            continue
        if listing.style_code.upper() in UNKNOWN_STYLE_CODES:
            result.unmatched.append(
                {**listing_summary(listing), "reason": "StockX gives no style code"}
            )
            continue
        open_listings[listing.listing_id] = listing

    pool: dict[str, InventoryUnit] = {}
    for unit in sorted(units.values(), key=lambda unit: unit.inventory_id):
        if not is_linkable(unit):
            continue
        if unit.inventory_id not in sheet_ids:
            result.not_in_sheet.append(unit.inventory_id)
            continue
        old = unit.stockx_listing_id
        if old in active_ids:
            continue
        if old:
            status = old_statuses.get(old)
            entry = {"inventory_id": unit.inventory_id, "listing_id": old, "listing_status": status}
            if status is None:
                result.stale_check_failed.append(entry)
                continue
            if status in SOLD_LISTING_STATUSES:
                result.awaiting_sale_sync.append(entry)
                continue
            if status not in FREE_LISTING_STATUSES:
                # Blank or unknown status: keep the link and report it, never guess.
                result.stale_check_failed.append(entry)
                continue
            changes_by_id[unit.inventory_id] = [FieldChange("stockx_listing_id", old, None)]
            result.unlinked_stale.append(entry)
        pool[unit.inventory_id] = unit

    units_by_listing = {
        listing_id: {
            inventory_id
            for inventory_id, unit in pool.items()
            if listing_matches_unit(listing, unit)
        }
        for listing_id, listing in open_listings.items()
    }
    listings_by_unit: dict[str, set[str]] = {inventory_id: set() for inventory_id in pool}
    for listing_id, inventory_ids in units_by_listing.items():
        for inventory_id in inventory_ids:
            listings_by_unit[inventory_id].add(listing_id)

    seen: set[str] = set()
    for listing_id in sorted(open_listings):
        if listing_id in seen:
            continue
        if not units_by_listing[listing_id]:
            seen.add(listing_id)
            result.unmatched.append(
                {
                    **listing_summary(open_listings[listing_id]),
                    "reason": "no Pending, Inventory or Consigned unit with this style code and size",
                }
            )
            continue
        group_listings, group_units = connected_group(listing_id, units_by_listing, listings_by_unit)
        seen |= group_listings
        listings_in_group = sorted(
            (open_listings[key] for key in group_listings), key=lambda listing: listing.listing_id
        )
        units_in_group = [pool[key] for key in sorted(group_units)]
        reason = group_hold_reason(listings_in_group, units_in_group, units_by_listing)
        if reason:
            for listing in listings_in_group:
                result.held.append(
                    {
                        **listing_summary(listing),
                        "reason": reason,
                        "inventory_ids": [
                            f"{unit.inventory_id} ({unit.status}, floor {format_floor(unit)})"
                            for unit in units_in_group
                        ],
                    }
                )
            continue
        for listing, unit in assign_units(listings_in_group, units_in_group):
            changes = changes_by_id.setdefault(unit.inventory_id, [])
            # A stale link being cleared is replaced by the new one in a single change.
            changes[:] = [c for c in changes if c.field != "stockx_listing_id"]
            changes.append(FieldChange("stockx_listing_id", unit.stockx_listing_id, listing.listing_id))
            new_status = status_change(listing, unit)
            if new_status:
                changes.append(FieldChange("status", unit.status, new_status))
            result.linked.append(
                {
                    **listing_summary(listing),
                    "inventory_id": unit.inventory_id,
                    "status": unit.status,
                    "new_status": new_status,
                    "replaced_listing_id": unit.stockx_listing_id,
                }
            )

    linked_ids = {entry["inventory_id"] for entry in result.linked}
    result.unlisted_units = sorted(set(pool) - linked_ids)
    return result, changes_by_id


def group_hold_reason(
    listings: list[Listing],
    units: list[InventoryUnit],
    units_by_listing: dict[str, set[str]],
) -> str | None:
    unit_ids = {unit.inventory_id for unit in units}
    if any(units_by_listing[listing.listing_id] != unit_ids for listing in listings):
        return "listings and units do not all match each other"
    if len(listings) > len(units):
        return f"{len(listings)} listings but only {len(units)} units"
    # With units left over, the earliest purchases are listed; that order must be known.
    if len(listings) < len(units) and any(purchase_day(unit) is None for unit in units):
        return "a unit's purchase date is unreadable, so the earliest purchases are unknown"
    return None


def assign_units(
    listings: list[Listing],
    units: list[InventoryUnit],
) -> list[tuple[Listing, InventoryUnit]]:
    """Choose which units are listed, then which listing each one gets.

    In rounds of preference (first choice, then second, then third), each
    listing still without a unit takes the earliest-purchased unit of that
    round's status (then lowest inventory ID), so the latest purchases stay
    unlinked. Then, among listings of one type paired with units of one
    status, higher asks take higher floors, so no listing starts below its own
    floor when that can be avoided."""

    remaining = sorted(units, key=lambda unit: (purchase_day(unit) or date.max, unit.inventory_id))
    waiting = sorted(listings, key=lambda listing: listing.listing_id)
    chosen: list[tuple[Listing, InventoryUnit]] = []
    for round_number in range(len(DEFAULT_PREFERENCE)):
        for listing in list(waiting):
            wanted = preference_for(listing)[round_number]
            unit = next((u for u in remaining if u.status.strip().lower() == wanted), None)
            if unit is not None:
                remaining.remove(unit)
                waiting.remove(listing)
                chosen.append((listing, unit))

    buckets: dict[tuple[str, str], tuple[list[Listing], list[InventoryUnit]]] = {}
    for listing, unit in chosen:
        bucket = buckets.setdefault((listing.inventory_type, unit.status.strip().lower()), ([], []))
        bucket[0].append(listing)
        bucket[1].append(unit)
    pairs: list[tuple[Listing, InventoryUnit]] = []
    for bucket_listings, bucket_units in buckets.values():
        bucket_listings.sort(
            key=lambda listing: (listing.amount is None, -(listing.amount or 0), listing.listing_id)
        )
        bucket_units.sort(
            key=lambda unit: (unit_floor(unit) is None, -(unit_floor(unit) or 0), unit.inventory_id)
        )
        pairs.extend(zip(bucket_listings, bucket_units))
    return pairs


@one_at_a_time("listing link")
def link_listing_manually(
    listing_id: str,
    inventory_id: str,
    *,
    apply: bool = False,
    reader: StockxSellingReader | None = None,
    sheet=None,
    repository: InventoryRepository | None = None,
    database_path: str | Path | None = None,
) -> ManualLinkResult:
    """Link one active listing to one unit. Raises ValueError, with a message
    for the user, when the link is not allowed."""

    repository = repository or InventoryRepository(database_path)
    listing_id = listing_id.strip()
    inventory_id = inventory_id.strip().upper()
    if not is_valid_inventory_id(inventory_id):
        raise ValueError(f"`{inventory_id}` is not an inventory ID.")
    units = {unit.inventory_id: unit for unit in repository.list_units()}
    unit = units.get(inventory_id)
    if unit is None:
        raise ValueError(f"`{inventory_id}` was not found.")
    if not is_linkable(unit):
        raise ValueError(
            f"`{inventory_id}` is {unit.status}; only Pending, Inventory or Consigned units can be linked."
        )
    resolved_sheet = sheet or get_inventory_sheet()
    if inventory_id not in sheet_inventory_ids(resolved_sheet.get_all_values()):
        raise ValueError(f"`{inventory_id}` has no Sheet row; run `inventory sync` to give its row an ID first.")

    reader = reader or StockxSellingReader(max_requests=1)
    try:
        listing = parse_listing(reader.listing(listing_id))
    except StockxReadError as exc:
        raise ValueError(f"Could not read StockX listing `{listing_id}`: {exc}") from None
    if listing.listing_id != listing_id:
        raise ValueError(f"StockX returned a different listing for `{listing_id}`.")
    if listing.status != ACTIVE_STATUS:
        raise ValueError(f"Listing `{listing_id}` is {listing.status or 'not active'}, not ACTIVE.")
    if listing.style_code.upper() not in UNKNOWN_STYLE_CODES and not styles_match(
        unit.style_code, listing.style_code
    ):
        raise ValueError(
            f"Style codes differ: listing {listing.style_code}, `{inventory_id}` {unit.style_code}."
        )
    if not sizes_match(unit.size, listing.size):
        raise ValueError(f"Sizes differ: listing {listing.size}, `{inventory_id}` {unit.size}.")
    if unit.stockx_listing_id == listing_id:
        raise ValueError(f"`{inventory_id}` is already linked to `{listing_id}`.")

    result = ManualLinkResult(
        listing=listing_summary(listing),
        inventory_id=inventory_id,
        status=unit.status,
        replaced_listing_id=unit.stockx_listing_id,
        new_status=status_change(listing, unit),
    )
    changes_by_id: dict[str, list[FieldChange]] = {}
    holder = next(
        (other for other in units.values() if other.stockx_listing_id == listing_id), None
    )
    if holder is not None:
        # Moving a listing off a Sold unit is how a wrong sale match is corrected.
        result.moved_from = holder.inventory_id
        # First, so the listing ID is free before the unique index sees it again.
        changes_by_id[holder.inventory_id] = [FieldChange("stockx_listing_id", listing_id, None)]
    changes_by_id[inventory_id] = [
        FieldChange("stockx_listing_id", unit.stockx_listing_id, listing_id)
    ]
    if result.new_status:
        changes_by_id[inventory_id].append(FieldChange("status", unit.status, result.new_status))
    if not apply:
        return result

    applied, conflicts = repository.apply_field_changes(
        changes_by_id, source=MANUAL_LINK_SOURCE, mark_sheet_pending=True
    )
    if conflicts:
        raise ValueError(
            f"{', '.join(sorted(conflicts))} changed while linking; run the command again."
            + (f" Saved: {', '.join(sorted(applied))}." if applied else "")
        )
    result.applied = True
    result.sheet = flush_pending(resolved_sheet, repository, applied)
    return result


def listing_matches_unit(listing: Listing, unit: InventoryUnit) -> bool:
    return styles_match(unit.style_code, listing.style_code) and sizes_match(unit.size, listing.size)


def is_linkable(unit: InventoryUnit) -> bool:
    # A unit on identity hold is skipped until its ID is back on its own row.
    return (unit.status.strip().lower() in LINKABLE_STATUSES and not unit.identity_hold
            and not set(unit.pending_sheet_fields) & {"__delete__", "__restore__"})


def preference_for(listing: Listing) -> tuple[str, ...]:
    return STATUS_PREFERENCE.get(listing.inventory_type, DEFAULT_PREFERENCE)


def status_change(listing: Listing, unit: InventoryUnit) -> str | None:
    """The status the listing type implies, when the unit has another one."""
    status = STATUS_FOR_TYPE.get(listing.inventory_type)
    if status is None or unit.status.strip().lower() == status.lower():
        return None
    return status


def unit_floor(unit: InventoryUnit) -> Decimal | None:
    """The payout floor; None when the unit's cost is unusable (blocked)."""
    return floor_for(unit).amount


def purchase_day(unit: InventoryUnit) -> date | None:
    return parse_sheet_date(unit.purchase_date)


def format_floor(unit: InventoryUnit) -> str:
    floor = unit_floor(unit)
    return "blocked" if floor is None else f"${floor}"


def sheet_inventory_ids(rows: list[list]) -> set[str]:
    columns = resolve_sheet_columns(rows[0] if rows else [], required=("inventory_id",))
    return {
        value
        for row in rows[1:]
        if is_valid_inventory_id(value := sheet_value(row, columns["inventory_id"]).upper())
    }


def listing_summary(listing: Listing) -> dict:
    return {
        "listing_id": listing.listing_id,
        "inventory_type": listing.inventory_type,
        "style_code": listing.style_code,
        "size": listing.size,
        "product_name": listing.product_name,
        "amount": listing.amount,
    }
