"""Live business purchase intake from the scanner (replaces ``purchase intake``).

Same review/confirm contract and UI as the isolated test intake: a reviewed
purchase becomes one permanent inventory ID per physical pair through the
shared allocator, with a ``phone_intake_batches`` receipt holding the whole
inventory before/after snapshots as the undo/audit record. A request UUID
retry returns the original IDs; reusing it with other details conflicts.

Business additions:

- duplicate review covers the business database and the Sheet: ``Sales`` rows
  with the same style and size (by their inventory ID), plus ID-less
  ``Sales by Other`` and ``ITEMS ON HOLD`` rows with the same style (and size,
  when the tab has a size column). Those rows are evidence for the owner only;
  they are never joined to a unit. Any evidence must be acknowledged.
- Sheet tabs are read only inside a review or confirm request, through the
  injected reader. Confirm re-reads them and requires the same evidence.
- confirm runs under the process-wide inventory lock ``purchase intake`` uses (never
  waiting: a busy lock is reported), and on PostgreSQL the repository locks
  inventory_units before rechecking the reviewed fingerprint.
- after commit each new unit is mirrored with ``purchase intake``'s own Sheet path
  (``sync_inventory_unit_to_sheet``: Total Cost formula/override). A nonblank
  receipt reference is refused before anything is read or saved ("Receipt
  references are not enabled yet"), so live intake never needs the Sheet's
  Receipt Reference header. A failure leaves the unit saved with a pending
  Sheet sync for the existing business Sheet retry; the unit is never rolled
  back after commit.

Construction reads nothing. Only the reviewed standalone handoff injects this
controller, and only when it records ``purchase_intake_approved: true``.
"""

from __future__ import annotations

import logging
import re

from services.inventory_jobs import InventoryBusy, exclusive
from services.inventory_repository import SYNCED, is_valid_inventory_id
from services.inventory_service import sync_inventory_batch_to_sheet
from services.phone_inventory import IntakeConflict, PhoneInventoryRepository, fingerprint, purchase_rows, purchase_size_key
from utils.stockx_identity import split_market_style_codes

SCOPE = "business"
LOCK_NAME = "purchase intake"
SALES_TAB = "Sales"
IDLESS_TABS = ("Sales by Other", "ITEMS ON HOLD")
REQUIRED_TABS = (SALES_TAB, *IDLESS_TABS)
MAX_EVIDENCE = 25
STYLE_HEADERS = {"style code", "style", "style #", "sku"}
SIZE_HEADERS = {"size"}
RECEIPT_REFERENCE_DISABLED = "Receipt references are not enabled yet"
logger = logging.getLogger(__name__)


def _refuse_receipt_reference(purchase):
    """Owner decision (2026-11-16): no receipt references in live intake yet, so
    live intake never needs the Sheet's Receipt Reference header. The column
    stays in the database; the isolated preview keeps the field."""
    if any(item.get("receipt_reference", "").strip() for item in purchase_rows(purchase)):
        raise ValueError(RECEIPT_REFERENCE_DISABLED)


def _style_codes(value):
    """Individual codes in a cell (slash-separated), ignoring dashes/spaces/case."""
    return set(split_market_style_codes(value))


def _size(value):
    from utils.size_normalization import normalize_size
    return normalize_size(value)


def _cell(row, index):
    return row[index] if index is not None and index < len(row) else ""


def _summary(row):
    return " · ".join(cell.strip() for cell in row if cell.strip())[:160]


def _check_tabs(tabs):
    if not isinstance(tabs, dict) or any(name not in tabs for name in REQUIRED_TABS):
        raise ValueError("The Sheet reader must supply Sales, Sales by Other and ITEMS ON HOLD.")
    for name in REQUIRED_TABS:
        rows = tabs[name]
        if (not isinstance(rows, list) or not rows or any(
                not isinstance(row, list) or any(not isinstance(cell, str) for cell in row) for row in rows)):
            raise ValueError(f"The {name} tab must be complete text rows with a header.")


def sheet_duplicate_evidence(purchase, tabs):
    """Rows a person should check before adding these pairs; never unit identity.

    Returns (Sales inventory IDs, evidence entries). Row numbers only locate
    evidence for the owner to inspect.
    """
    from services.sheets import normalize_header, resolve_sheet_columns

    _check_tabs(tabs)
    styles, size = _style_codes(purchase["style_code"]), purchase_size_key(purchase)
    if not styles:
        return [], []
    ids, evidence = [], []
    sales = tabs[SALES_TAB]
    columns = resolve_sheet_columns(sales[0], required=("inventory_id", "style_code", "size"))
    id_col, style_col, size_col = (columns[name] - 1 for name in ("inventory_id", "style_code", "size"))
    for number, row in enumerate(sales[1:], 2):
        row_size = _size(_cell(row, size_col))
        missing_size = row_size in {"", "-", "—", "N/A", "NA", "NONE", "NULL"}
        if styles & _style_codes(_cell(row, style_col)) and (missing_size or row_size == size):
            inventory_id = _cell(row, id_col).strip().upper()
            if not missing_size and is_valid_inventory_id(inventory_id):
                ids.append(inventory_id)
            evidence.append({"tab": SALES_TAB, "row": number,
                             "inventory_id": inventory_id if is_valid_inventory_id(inventory_id) else None,
                             "size_checked": not missing_size, "text": _summary(row)})
    for name in IDLESS_TABS:
        rows = tabs[name]
        headers = [normalize_header(value) for value in rows[0]]
        style_cols = [i for i, value in enumerate(headers) if value in STYLE_HEADERS]
        size_cols = [i for i, value in enumerate(headers) if value in SIZE_HEADERS]
        for number, row in enumerate(rows[1:], 2):
            if not any(cell.strip() for cell in row):
                continue
            if style_cols:
                matched = any(styles & _style_codes(_cell(row, i)) for i in style_cols)
            else:
                # No style column (e.g. a free-text ITEM): look for the code in any cell.
                text = re.sub(r"[^0-9A-Z]", "", " ".join(row).upper())
                matched = any(len(code) >= 5 and code in text for code in styles)
            if not matched:
                continue
            row_sizes = [_size(_cell(row, i)) for i in size_cols]
            known_sizes = [value for value in row_sizes if value not in {"", "-", "—", "N/A", "NA", "NONE", "NULL"}]
            size_checked = bool(known_sizes)
            if size_checked and size not in known_sizes:
                continue
            evidence.append({"tab": name, "row": number, "inventory_id": None,
                             "size_checked": size_checked, "text": _summary(row)})
    return sorted(set(ids)), evidence


def describe_evidence(entry):
    where = f"{entry['tab']} {entry['inventory_id']}" if entry["inventory_id"] else f"{entry['tab']} row {entry['row']}"
    size_note = "" if entry["size_checked"] else " (style only; size unavailable)"
    return f"{where}{size_note}: {entry['text'] or 'blank'}"


class BusinessPurchaseIntake:
    """Owner purchase intake on the shared business database; construction runs nothing."""

    scope = SCOPE

    def __init__(self, *, engine, sheet_factory, tab_reader, sync_unit=None):
        if engine is None or not callable(sheet_factory) or not callable(tab_reader):
            raise ValueError("Supply the shared engine, the Sales Sheet factory and the tab reader.")
        if sync_unit is None:
            from services.inventory_service import sync_inventory_unit_to_sheet as sync_unit
        if not callable(sync_unit):
            raise ValueError("Supply the existing Sheet sync callable.")
        self.engine = engine
        self.repository = PhoneInventoryRepository.for_engine(engine)
        self.sheet_factory, self.tab_reader, self.sync_unit = sheet_factory, tab_reader, sync_unit

    # Reads used by the purchase page.
    def phone_units(self):
        return self.repository.phone_units()

    def purchase_sources(self):
        return self.repository.purchase_sources()

    def purchase_source_counts(self):
        return self.repository.purchase_source_counts()

    def sheet_sync_states(self, inventory_ids):
        result = []
        for inventory_id in inventory_ids:
            unit = self.repository.get(inventory_id)
            if unit is None:
                raise ValueError("Inventory ID was not found.")
            result.append({"inventory_id": inventory_id, "sheet_sync_status": unit.sheet_sync_status})
        return result

    def _evidence(self, purchase):
        try:
            tabs = self.tab_reader()
            sales_ids, evidence_by_row = set(), {}
            for item in purchase_rows(purchase):
                ids, matches = sheet_duplicate_evidence(item, tabs)
                sales_ids.update(ids)
                for match in matches:
                    evidence_by_row[match["tab"], match["row"]] = match
            evidence = list(evidence_by_row.values())
        except Exception as exc:
            # Never log provider text or credentials, only the failure type.
            logger.warning("Purchase duplicate check could not read the Sheet (%s)", type(exc).__name__)
            raise IntakeConflict("Could not read the Google Sheet for the duplicate check. "
                                 "Nothing was saved; retry Review purchase.") from None
        return sales_ids, evidence, fingerprint(evidence)

    def review(self, purchase):
        _refuse_receipt_reference(purchase)
        result = self.repository.review(purchase)
        # Recover a committed request from the database even if Sheets is down.
        sales_ids, evidence, digest = (set(), [], "saved") if result["existing_ids"] else self._evidence(purchase)
        result["snapshot"] = f"{result['snapshot']}:{digest}"
        result["possible_duplicates"] = sorted(set(result["possible_duplicates"]) | set(sales_ids))
        result["sheet_evidence"] = [describe_evidence(entry) for entry in evidence[:MAX_EVIDENCE]]
        if len(evidence) > MAX_EVIDENCE:
            result["sheet_evidence"].append(f"…and {len(evidence) - MAX_EVIDENCE} more Sheet rows.")
        result["mode"] = SCOPE
        return result

    def confirm(self, purchase, snapshot, *, acknowledge_duplicates=False):
        _refuse_receipt_reference(purchase)
        inventory_snapshot, _, sheet_digest = str(snapshot).partition(":")
        if not inventory_snapshot or not sheet_digest:
            raise IntakeConflict("Review the purchase again before saving.")
        try:
            lock = exclusive(LOCK_NAME, wait_seconds=0)
            lock.__enter__()
        except InventoryBusy as exc:
            raise IntakeConflict(f"Busy: {exc}. Nothing was saved; retry shortly.") from None
        try:
            with self.engine.connect() as connection:
                existing = self.repository._existing(connection, purchase)
            if existing:
                # A retry after a lost reply: return the original IDs and only
                # finish any pending Sheet mirror, like re-running purchase intake.
                self._mirror(existing, batch="items" in purchase)
                return existing, False
            sales_ids, evidence, digest = self._evidence(purchase)
            if digest != sheet_digest:
                raise IntakeConflict("The Sheet changed since review. Review again before saving.")
            if (evidence or sales_ids) and not acknowledge_duplicates:
                raise IntakeConflict("Review the possible existing pairs and confirm these are additional physical units.")
            ids, created = self.repository.confirm(purchase, inventory_snapshot,
                                                   acknowledge_duplicates=acknowledge_duplicates)
            self._mirror(ids, batch="items" in purchase)
            return ids, created
        finally:
            lock.__exit__(None, None, None)

    def _mirror(self, ids, *, batch):
        """Mirror the saved inventory; failures stay pending, never roll back."""
        pending = [unit for unit in (self.repository.get(inventory_id) for inventory_id in ids)
                   if unit is not None and unit.sheet_sync_status != SYNCED]
        if not pending:
            return
        try:
            sheet = self.sheet_factory()
        except Exception as exc:
            logger.warning("Purchase Sheet mirror unavailable (%s); units stay pending", type(exc).__name__)
            for unit in pending:
                self._mark_failed(unit.inventory_id, RuntimeError("The Google Sheet could not be opened."))
            return
        if batch:
            sync_inventory_batch_to_sheet(pending, sheet=sheet, repository=self.repository)
            return
        for unit in pending:
            try:
                self.sync_unit(unit, sheet=sheet, repository=self.repository)
            except Exception as exc:
                logger.warning("Purchase Sheet mirror failed (%s); unit stays pending", type(exc).__name__)
                self._mark_failed(unit.inventory_id, RuntimeError("Sheet update did not complete."))

    def _mark_failed(self, inventory_id, error):
        try:
            self.repository.mark_sheet_sync_failed(inventory_id, error)
        except Exception as exc:
            logger.warning("Could not record a pending Sheet sync (%s)", type(exc).__name__)


def existing_sheet_tabs():
    """Read the three tabs from the configured Sheet; called only inside a request."""
    import os
    from utils.sheets_api import get_sheet

    sheet_id = os.getenv("SHEET_ID", "").strip()
    if not sheet_id:
        raise ValueError("SHEET_ID is not configured.")
    return {name: get_sheet(sheet_id, name).get_all_values() for name in REQUIRED_TABS}


def business_purchase_intake(engine):
    """The live controller bound to the existing ``purchase intake`` Sheet services."""
    from services.sheets import get_inventory_sheet
    return BusinessPurchaseIntake(engine=engine, sheet_factory=get_inventory_sheet,
                                  tab_reader=existing_sheet_tabs)
