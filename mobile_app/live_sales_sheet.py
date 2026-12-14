"""The live inventory Sheet, adapted for the reviewed app workflows.

Workflows compare whole-tab snapshots before and after each write and refuse
anything they did not intend. The live Sheet computes Profit and Margin, so a
recorded sale changes them without anyone touching those cells; they are
blanked in every view this adapter returns and can never be written.

Writes are limited to: single cells (never Profit/Margin), deleting one
verified row, and re-inserting a deleted row's saved formulas at its old
position. Each write first re-reads the tab and requires it to equal the
reviewed snapshot, then re-reads it again afterwards. Everything runs under the
shared inventory job lock, so app actions never interleave with scheduled
jobs, purchase intake-style purchases or another app action.
"""
from __future__ import annotations

import re
import threading

from mobile_app.direct_sales import CopiedSalesSheet
from services.inventory_jobs import exclusive
from services.sheets import resolve_sheet_columns

DERIVED_FIELDS = ("profit", "margin")
A1_CELL = re.compile(r"([A-Z]{1,3})([1-9][0-9]*)\Z")
LOCK_WAIT_SECONDS = 20


class SheetChanged(ValueError):
    pass


class _InventoryJobLock:
    """``with sheet._lock:`` takes the process-wide inventory job lock (re-entrant)."""

    def __init__(self):
        self._local = threading.local()

    def __enter__(self):
        held = exclusive("an app action", wait_seconds=LOCK_WAIT_SECONDS)
        held.__enter__()
        self._local.__dict__.setdefault("stack", []).append(held)
        return self

    def __exit__(self, *exc):
        return self._local.stack.pop().__exit__(*exc)


def _column_number(letters):
    number = 0
    for letter in letters:
        number = number * 26 + ord(letter) - ord("A") + 1
    return number


class LiveSalesSheet(CopiedSalesSheet):
    """Same interface as the copied Sales tab; backed by the live worksheet."""

    def __init__(self, worksheet_factory):
        # Deliberately not calling CopiedSalesSheet.__init__: nothing is copied.
        if not callable(worksheet_factory):
            raise ValueError("Supply the live inventory worksheet factory.")
        self._factory = worksheet_factory
        self._worksheet = None
        self._lock = _InventoryJobLock()
        self._path = None

    def _ws(self):
        if self._worksheet is None:
            self._worksheet = self._factory()
        return self._worksheet

    @staticmethod
    def _derived(headers):
        columns = resolve_sheet_columns(headers or [])
        return {columns[name] - 1 for name in DERIVED_FIELDS if name in columns}

    @classmethod
    def masked(cls, rows):
        rows = [["" if cell is None else str(cell) for cell in row] for row in rows]
        if not rows:
            return rows
        derived = cls._derived(rows[0])
        return [rows[0]] + [["" if index in derived else cell for index, cell in enumerate(row)]
                            for row in rows[1:]]

    def get_all_values(self):
        return self.masked(self._ws().get_all_values())

    def col_values(self, one_based_column):
        return self._ws().col_values(one_based_column)

    def row_formulas(self, row_number):
        """The row as typed (formulas, not results), padded to the header width."""
        if type(row_number) is not int or row_number < 2:
            raise ValueError("Choose one inventory row.")
        headers = self._ws().row_values(1)
        values = self._ws().row_values(row_number, value_render_option="FORMULA")
        values = ["" if cell is None else str(cell) for cell in values]
        return values + [""] * (len(headers) - len(values))

    def batch_update(self, updates, value_input_option):
        if value_input_option != "USER_ENTERED":
            raise ValueError("Write user-entered cells only.")
        headers = self._ws().row_values(1)
        derived = self._derived(headers)
        checked = []
        for update in updates:
            match = A1_CELL.fullmatch(update.get("range", ""))
            values = update.get("values")
            if not match or not isinstance(values, list) or len(values) != 1 or len(values[0]) != 1:
                raise ValueError("Each Sheet update must target one cell.")
            if int(match.group(2)) < 2 or _column_number(match.group(1)) - 1 in derived:
                raise ValueError("Headers, Profit and Margin are never written.")
            checked.append({"range": update["range"], "values": [[values[0][0]]]})
        if checked:
            self._ws().batch_update(checked, value_input_option="USER_ENTERED")

    def replace_reviewed(self, before, after, *, inserted_formulas=None):
        """Apply the one reviewed change from ``before`` to ``after``.

        Supports cell edits, deleting one row, or re-inserting one row from its
        saved formulas. Anything else, or a tab that changed since review, is
        refused before writing.
        """
        with self._lock:
            self._validate(before)
            self._validate(after)
            current = self.get_all_values()
            if current == after:
                return
            if current != before:
                raise SheetChanged("The Sheet changed. Review again.")
            if before[0] != after[0]:
                raise ValueError("Sheet headers are never changed here.")
            if len(after) == len(before):
                self._write_cells(before, after)
            elif len(after) == len(before) - 1:
                position = self._first_difference(before, after)
                if after != before[:position] + before[position + 1:]:
                    raise ValueError("Only one whole row can be removed.")
                self._ws().delete_rows(position + 1)
            elif len(after) == len(before) + 1:
                position = self._first_difference(before, after)
                if after != before[:position] + [after[position]] + before[position:]:
                    raise ValueError("Only one whole row can be restored.")
                self._insert(after, position, inserted_formulas)
            else:
                raise ValueError("Only one reviewed row can change.")
            if self.get_all_values() != after:
                raise SheetChanged("Unexpected Sheet changes. Review before retrying.")

    @staticmethod
    def _first_difference(before, after):
        for index in range(1, min(len(before), len(after))):
            if before[index] != after[index]:
                return index
        return min(len(before), len(after))

    def _write_cells(self, before, after):
        from services.sheets import column_letter
        updates = []
        for index in range(1, len(after)):
            left, right = before[index], after[index]
            for column in range(max(len(left), len(right))):
                old = left[column] if column < len(left) else ""
                new = right[column] if column < len(right) else ""
                if old != new:
                    updates.append({"range": f"{column_letter(column + 1)}{index + 1}", "values": [[new]]})
        if updates:
            self.batch_update(updates, value_input_option="USER_ENTERED")

    def _insert(self, after, position, formulas):
        headers = after[0]
        if (not isinstance(formulas, list) or len(formulas) != len(headers)
                or any(not isinstance(cell, str) for cell in formulas)):
            raise ValueError("The deleted row's saved formulas are needed to restore it.")
        id_column = resolve_sheet_columns(headers, required=("inventory_id",))["inventory_id"] - 1
        row = after[position]
        if (id_column >= len(row) or not row[id_column].strip()
                or formulas[id_column].strip().upper() != row[id_column].strip().upper()):
            raise ValueError("The saved row belongs to another inventory ID.")
        self._ws().insert_row(formulas, index=position + 1, value_input_option="USER_ENTERED",
                              inherit_from_before=True)

    def append_copied_row(self, row):
        raise ValueError("Add purchases through the reviewed purchase flow.")


def live_sales_sheet():
    from services.sheets import get_inventory_sheet
    return LiveSalesSheet(get_inventory_sheet)
