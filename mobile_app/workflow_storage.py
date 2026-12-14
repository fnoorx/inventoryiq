"""Storage guards for isolated workflows and a local PostgreSQL rehearsal copy."""
from pathlib import Path
import re

from services.database_config import DEFAULT_SQLITE_PATH


# Scopes whose workflows share one PostgreSQL inventory with the business app.
SHARED_SCOPES = ('business_rehearsal', 'business')


def validate_workflow_storage(engine, scope, test_database_path):
    if scope == 'business':
        # Production: the business app's own shared PostgreSQL engine. The
        # starter supplies it only after the reviewed handoff approves workflows.
        if test_database_path is not None or engine.dialect.name != 'postgresql':
            raise ValueError('Business workflows require the shared PostgreSQL database.')
        return None
    if scope == 'business_rehearsal':
        url = engine.url
        if (test_database_path is not None or engine.dialect.name != 'postgresql'
                or url.host != '127.0.0.1' or url.query
                or re.fullmatch(r'[a-z][a-z0-9_]{0,50}_rehearsal', url.database or '') is None):
            raise ValueError('Business rehearsal requires an explicitly bound local PostgreSQL rehearsal database.')
        return None
    if scope != 'isolated_test' or not test_database_path:
        raise ValueError('Use an explicitly isolated test database.')
    path, default = Path(test_database_path).resolve(), DEFAULT_SQLITE_PATH.resolve()
    if (engine.dialect.name != 'sqlite' or not engine.url.database or engine.url.query
            or engine.url.database == ':memory:' or Path(engine.url.database).resolve() != path
            or not path.is_file() or path == default
            or (default.is_file() and path.samefile(default))):
        raise ValueError('Use an existing separate SQLite test database.')
    return path


def begin_workflow_write(connection):
    """Serialize reviewed inventory writes before reading the confirmation snapshot.

    PostgreSQL's table lock also conflicts with ordinary inventory DML from
    other transactions. It is held until the caller commits or rolls back.
    """
    if connection.dialect.name == 'sqlite':
        connection.exec_driver_sql('BEGIN IMMEDIATE')
    elif connection.dialect.name == 'postgresql':
        connection.exec_driver_sql('LOCK TABLE inventory_units IN SHARE ROW EXCLUSIVE MODE')
    else:
        raise ValueError('Unsupported workflow database.')


def validate_copied_workflow_sheet(sheet, scope):
    from mobile_app.direct_sales import CopiedSalesSheet
    if scope == 'business':
        from mobile_app.live_sales_sheet import LiveSalesSheet
        if type(sheet) is not LiveSalesSheet:
            raise ValueError('Business workflows require the guarded live Sheet adapter.')
    elif scope == 'business_rehearsal':
        # Imported lazily: the wrapper itself subclasses CopiedSalesSheet.
        from mobile_app.rehearsal_workflows import WorkbookSalesCopy
        if type(sheet) is not WorkbookSalesCopy:
            raise ValueError('Rehearsal requires the shared copied workbook adapter.')
    elif scope == 'isolated_test':
        if type(sheet) is not CopiedSalesSheet:
            raise ValueError('Use an isolated copied Sales tab.')
    else:
        raise ValueError('Unsupported copied-Sheet scope.')
