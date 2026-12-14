"""Explicit local-copy workflow bundle. Never used by production startup."""
from mobile_app.direct_sales import CopiedSalesSheet, FakeListingReader


class WorkbookSalesCopy(CopiedSalesSheet):
    """One Sales tab shared by the service fakes and reviewed workflows.

    There is a single lock and persistence file; a second cached Sheet would
    otherwise let intake and Edit overwrite each other's copied data.
    """
    def __init__(self, workbook):
        from mobile_app.rehearsal_fakes import RehearsalWorkbook
        if type(workbook) is not RehearsalWorkbook:
            raise ValueError("Use the local rehearsal workbook.")
        self.workbook = workbook
        self._lock = workbook._lock
        self._validate(self.get_all_values())

    def get_all_values(self):
        return self.workbook.sales.get_all_values()

    def col_values(self, one_based_column):
        return self.workbook.sales.col_values(one_based_column)

    def batch_update(self, updates, value_input_option):
        if value_input_option != "USER_ENTERED":
            raise ValueError("Use copied user-entered cells.")
        return self.workbook.sales.batch_update(updates, value_input_option=value_input_option)

    def replace_reviewed(self, before, after):
        with self._lock:
            self._validate(before)
            self._validate(after)
            current = self.get_all_values()
            if current == after:
                return
            if current != before:
                raise ValueError("Copied Sales changed. Review again.")
            self._replace(after)

    def _replace(self, rows):
        from mobile_app.rehearsal_fakes import SALES_TAB
        previous = self.workbook._tabs[SALES_TAB]
        self.workbook._tabs[SALES_TAB] = [row[:] for row in rows]
        try:
            self.workbook._save()
        except Exception:
            # If replacement happened before the reply failed, reload that
            # durable result so the controller's recovery can recognize it.
            import json
            try:
                saved = json.loads(self.workbook.path.read_text(encoding="utf-8"))[SALES_TAB]
                self._validate(saved)
                self.workbook._tabs[SALES_TAB] = saved
            except (OSError, ValueError, TypeError, KeyError):
                self.workbook._tabs[SALES_TAB] = previous
            raise
        if self.get_all_values() != rows:
            raise ValueError("Unexpected copied Sales changes. Review again.")

    def append_copied_row(self, row):
        with self._lock:
            rows = self.get_all_values() + [row[:]]
            self._validate(rows)
            self._replace(rows)


def build_rehearsal_workflows(engine, workbook, *, reader_factory=None):
    from mobile_app.workflow_storage import validate_workflow_storage
    from mobile_app.inventory_edits import IsolatedInventoryEdits
    from mobile_app.inventory_lifecycle import IsolatedInventoryLifecycle
    from mobile_app.isolated_receiving import IsolatedReceiving
    from mobile_app.cartons import IsolatedCartonPacking
    from mobile_app.direct_sales import IsolatedDirectSales
    from mobile_app.shipments import IsolatedShipments
    from mobile_app.sync_resolution import SyncResolution
    from services.repricer_exception import RepricerException
    from services.phone_inventory import PhoneInventoryRepository
    from services.repricer_log import RepricerLog

    scope = "business_rehearsal"
    validate_workflow_storage(engine, scope=scope, test_database_path=None)
    if not callable(reader_factory):
        raise ValueError("Supply the rehearsal's shared fake seller.")
    sheet = WorkbookSalesCopy(workbook)
    reader = FakeListingReader()  # unknown linked listings stay blocked
    common = dict(engine=engine, scope=scope, test_database_path=None)
    return {
        "inventory_edits": IsolatedInventoryEdits(**common),
        "inventory_lifecycle": IsolatedInventoryLifecycle(**common, sheet=sheet, listing_reader=reader),
        "receiving": IsolatedReceiving(**common, sheet=sheet),
        "carton_packing": IsolatedCartonPacking(**common),
        "direct_sales": IsolatedDirectSales(**common, sheet=sheet, listing_reader=reader),
        "shipments": IsolatedShipments(**common),
        "sync_resolution": SyncResolution(**common, sheet=sheet),
        "repricer_exception": RepricerException(scope=scope, repository=PhoneInventoryRepository.for_engine(engine),
            log=RepricerLog.for_engine(engine), reader_factory=reader_factory, sheet_factory=lambda: workbook.sales),
    }
