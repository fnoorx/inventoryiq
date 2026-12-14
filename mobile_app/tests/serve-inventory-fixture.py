"""Loopback-only UI fixture; synthetic data in a separate Codex test database."""
from pathlib import Path

from mobile_app.server import create_app
from services.phone_inventory import PhoneInventoryRepository
from mobile_app.stock import sqlite_reader


class NoCatalog:
    def lookup(self, gtin):
        return {"status": "not_found", "gtin": gtin, "product": None}


if __name__ == "__main__":
    repository = PhoneInventoryRepository(Path("tmp/codex-inventory-browser.sqlite3"))
    create_app(catalog=NoCatalog(), inventory=repository, inventory_browser=sqlite_reader(repository.database_path),
               purchase_sources=lambda: ["S4", "S5", "S6", "S3", "S2", "S1", "S7"]).run(host="127.0.0.1", port=8766, use_reloader=False)
