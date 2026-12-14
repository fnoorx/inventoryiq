"""Explicit, isolated development storage. Never use bot environment DB settings."""
from pathlib import Path
import threading


LOCAL_DATABASE = Path(__file__).resolve().parent / ".local" / "phone-inventory.sqlite3"


class LocalInventory:
    def __init__(self, database_path=None):
        self.database_path = Path(database_path) if database_path is not None else None
        self._repository = None
        self._browser = None
        self._sheet_intake = None
        self._lock = threading.Lock()

    @property
    def repository(self):
        with self._lock:
            if self._repository is None:
                from services.phone_inventory import PhoneInventoryRepository
                # Explicit path overrides DATABASE_URL and INVENTORY_DATABASE_PATH.
                self._repository = PhoneInventoryRepository(self.database_path or LOCAL_DATABASE)
            return self._repository

    def review(self, purchase):
        return self.repository.review(purchase)

    def confirm(self, purchase, snapshot, **kwargs):
        ids, created = self.repository.confirm(purchase, snapshot, **kwargs)
        if self._sheet_intake is not None and (created or any(
                self.repository.get(inventory_id).sheet_sync_status != "synced" for inventory_id in ids)):
            try:
                self._sheet_intake.mirror_purchase(purchase["request_id"])
            except Exception as exc:
                for inventory_id in ids:
                    self.repository.mark_sheet_sync_failed(inventory_id, exc)
        return ids, created

    def enable_sheet_intake(self, adapter):
        from mobile_app.isolated_sheet_intake import IsolatedSheetIntake
        if not isinstance(adapter, IsolatedSheetIntake) or adapter.repository is not self.repository:
            raise ValueError("Use an isolated copied-Sheet adapter for this inventory.")
        self._sheet_intake = adapter

    def sheet_sync_states(self, inventory_ids):
        result = []
        for inventory_id in inventory_ids:
            unit = self.repository.get(inventory_id)
            if unit is None:
                raise ValueError("Test inventory ID was not found.")
            result.append({"inventory_id": inventory_id, "sheet_sync_status": unit.sheet_sync_status,
                           "sheet_sync_error": unit.sheet_sync_error})
        return result

    def phone_units(self):
        return self.repository.phone_units()

    def purchase_sources(self):
        return self.repository.purchase_sources()

    def purchase_source_counts(self):
        return self.repository.purchase_source_counts()

    def browse(self, **kwargs):
        return self._inventory_browser().browse(**kwargs)

    def detail(self, inventory_id):
        return self._inventory_browser().detail(inventory_id)

    def _inventory_browser(self):
        # Initialize only the explicitly isolated test DB, then open it read-only.
        repository = self.repository
        with self._lock:
            if self._browser is None:
                from mobile_app.stock import sqlite_reader
                self._browser = sqlite_reader(repository.database_path)
        return self._browser
