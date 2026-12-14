"""Disposable PostgreSQL and copied-Sheet purchase rehearsal, never business-wired."""
from sqlalchemy import event, select, update
from sqlalchemy.pool import StaticPool

from mobile_app.business_purchase_review import review_purchase_evidence
from mobile_app.direct_sales import CopiedSalesSheet
from mobile_app.isolated_sheet_intake import FIELDS, IsolatedSheetIntake
from services.database_tables import inventory_units
from services.inventory_repository import utc_now
from services.phone_inventory import PhoneInventoryRepository, fingerprint, normalize_purchase, snapshot
from services.sheets import resolve_sheet_columns


class PostgresCopiedPurchase:
    """Explicit test gate; only session-local PostgreSQL tables can be mutated."""

    def __init__(self, *, engine, sheet, other_tabs, scope, enabled=False):
        url = engine.url
        if (enabled is not True or scope != "isolated_test" or engine.dialect.name != "postgresql"
                or url.host != "127.0.0.1" or url.port != 5432 or url.username != "inventoryiq"
                or url.password != "local-development-only" or not (url.database or "").startswith("inventoryiq")
                or not isinstance(engine.pool, StaticPool) or type(sheet) is not CopiedSalesSheet):
            raise ValueError("Use explicitly enabled local PostgreSQL temporary tables and a copied Sheet.")
        if not isinstance(other_tabs, dict) or set(other_tabs) != {"Sales by Other", "ITEMS ON HOLD"}:
            raise ValueError("Supply both copied historical tabs.")
        self.engine, self.sheet, self.other_tabs = engine, sheet, other_tabs
        # A lost/recreated connection must never fall back to permanent tables.
        def temporary_search_path(dbapi_connection, _record):
            with dbapi_connection.cursor() as cursor:
                cursor.execute("SET search_path TO pg_temp")
            dbapi_connection.commit()
        event.listen(engine, "connect", temporary_search_path)
        with engine.begin() as connection:
            connection.exec_driver_sql("SET search_path TO pg_temp")
        self.repo = PhoneInventoryRepository.__new__(PhoneInventoryRepository)
        self.repo.engine = engine
        self._check_temporary()

    def _check_temporary(self):
        with self.engine.connect() as connection:
            for name in ("inventory_units", "inventory_id_sequence", "phone_intake_batches"):
                if connection.exec_driver_sql("SELECT to_regclass(%s)", ("pg_temp." + name,)).scalar_one() is None:
                    raise ValueError("All three purchase tables must be session-local temporary tables.")

    def _state(self, purchase):
        self._check_temporary()
        with self.engine.connect() as connection:
            rows = snapshot(connection)
        tabs = {"Sales": self.sheet.get_all_values(), **self.other_tabs}
        return review_purchase_evidence(purchase=purchase, inventory_snapshot=rows, tabs=tabs), fingerprint(rows)

    def review(self, purchase):
        with self.sheet._lock:
            return self._state(purchase)[0]

    def confirm(self, purchase, expected_digest, *, acknowledge_duplicates=False):
        normalized = normalize_purchase(purchase)
        with self.sheet._lock:
            # Durable batch receipt is authoritative after an uncertain reply.
            with self.engine.connect() as connection:
                existing = self.repo._existing(connection, normalized)
            if existing:
                return {"inventory_ids": existing, "created": False, "mirror": "check_saved_state"}
            evidence, reviewed_inventory = self._state(purchase)
            if evidence.digest != expected_digest:
                raise ValueError("Evidence changed; review again.")
            if any(rows for _, rows in evidence.idless_rows_to_review):
                raise ValueError("Historical ID-less rows require independent review; creation remains blocked.")
            if evidence.possible_inventory_ids and not acknowledge_duplicates:
                raise ValueError("Review possible existing physical units.")
            before = self.sheet.get_all_values()
            columns = resolve_sheet_columns(before[0], required=FIELDS)
            repo_review = self.repo.review(normalized)
            if repo_review["snapshot"] != reviewed_inventory:
                raise ValueError("Inventory changed; review again.")
            ids, created = self.repo.confirm(normalized, repo_review["snapshot"],
                                             acknowledge_duplicates=acknowledge_duplicates)
            if not created:
                return {"inventory_ids": ids, "created": False, "mirror": "check_saved_state"}
            states = []
            for inventory_id in ids:
                try:
                    # Every append uses a fresh full-tab snapshot and never
                    # retries automatically after a possibly successful reply.
                    current = self.sheet.get_all_values()
                    if current != before:
                        raise ValueError("Copied Sheet changed before append.")
                    with self.engine.connect() as connection:
                        unit = connection.execute(select(inventory_units).where(
                            inventory_units.c.inventory_id == inventory_id)).mappings().one()
                    expected = IsolatedSheetIntake._expected(unit)
                    id_col = columns["inventory_id"] - 1
                    if any(len(row) > id_col and row[id_col].strip().upper() == inventory_id for row in current[1:]):
                        raise ValueError("Copied Sheet already contains this ID.")
                    row = [""] * len(current[0])
                    for field, value in expected.items():
                        row[columns[field] - 1] = value
                    self.sheet.append_copied_row(row)
                    if self.sheet.get_all_values() != current + [row]:
                        raise ValueError("Copied Sheet changed during append.")
                    with self.engine.begin() as connection:
                        saved = connection.execute(select(inventory_units).where(
                            inventory_units.c.inventory_id == inventory_id)).mappings().one()
                        if dict(saved) != dict(unit):
                            raise ValueError("Unit changed during append.")
                        connection.execute(update(inventory_units).where(
                            inventory_units.c.inventory_id == inventory_id).values(
                            sheet_row=len(current) + 1, sheet_sync_status="synced", sheet_sync_error=None,
                            sheet_synced_at=utc_now(), updated_at=utc_now()))
                    before = current + [row]
                    states.append("synced")
                except Exception:
                    # This status does not trigger a blind re-append. The batch
                    # and IDs stay durable for an explicit reviewed recovery.
                    self.repo.mark_sheet_sync_failed(inventory_id, RuntimeError("Copied Sheet outcome needs review"))
                    states.append("needs_review")
                    break
            return {"inventory_ids": ids, "created": True, "mirror": states}
