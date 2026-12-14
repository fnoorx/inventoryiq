"""Read-only evidence for a future reviewed purchase; no writer is exposed.

Materialized snapshots are caller-supplied and may contain sensitive business
information. The caller must protect and retain them for the later review.
"""
from dataclasses import dataclass

from services.phone_inventory import fingerprint, normalize_purchase, possible_duplicates
from services.sheets import resolve_sheet_columns

REQUIRED_TABS = ("Sales", "Sales by Other", "ITEMS ON HOLD")


@dataclass(frozen=True)
class PurchaseReviewEvidence:
    digest: str
    possible_inventory_ids: tuple[str, ...]
    # Row numbers locate evidence for a person to inspect, never unit identity.
    idless_rows_to_review: tuple[tuple[str, tuple[int, ...]], ...]
    write_enabled: bool = False


def review_purchase_evidence(*, purchase, inventory_snapshot, tabs):
    normalized = normalize_purchase(purchase)
    if not isinstance(inventory_snapshot, list) or any(not isinstance(row, dict) for row in inventory_snapshot):
        raise ValueError("Supply the complete inventory snapshot.")
    if not isinstance(tabs, dict) or any(name not in tabs for name in REQUIRED_TABS):
        raise ValueError("Supply all three complete Sheet tab snapshots.")
    for rows in tabs.values():
        if (not isinstance(rows, list) or not rows or any(not isinstance(row, list)
                or any(not isinstance(cell, str) for cell in row) for row in rows)):
            raise ValueError("Supply each complete tab as text rows with a header.")
    columns = resolve_sheet_columns(tabs["Sales"][0], required=("inventory_id",))
    id_column = columns["inventory_id"] - 1
    ids = [row[id_column].strip().upper() for row in tabs["Sales"][1:]
           if len(row) > id_column and row[id_column].strip()]
    if len(ids) != len(set(ids)):
        raise ValueError("Sales contains duplicate inventory IDs; review is required.")
    # ID-less tabs cannot be joined by style/size or guessed away. Every
    # nonblank row remains for independent human review of historical evidence.
    unresolved = tuple((name, tuple(i for i, row in enumerate(tabs[name][1:], 2)
                                  if any(cell.strip() for cell in row)))
                       for name in REQUIRED_TABS[1:])
    try:
        possible = tuple(possible_duplicates(inventory_snapshot, normalized))
    except (KeyError, TypeError, AttributeError):
        raise ValueError("The inventory snapshot is incomplete.") from None
    state = {"purchase": normalized, "inventory": inventory_snapshot, "tabs": tabs}
    return PurchaseReviewEvidence(fingerprint(state), possible, unresolved)
