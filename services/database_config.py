import os
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_SQLITE_PATH = ROOT_DIR / "data" / "inventoryiq.db"


def resolve_database_url(
    default_sqlite_path: str | Path = DEFAULT_SQLITE_PATH,
    *,
    database_path: str | Path | None = None,
) -> str:
    if database_path is None:
        configured_url = os.getenv("DATABASE_URL", "").strip()
        if configured_url:
            return configured_url
        database_path = os.getenv("INVENTORY_DATABASE_PATH") or default_sqlite_path

    sqlite_path = Path(database_path).resolve()
    return f"sqlite:///{sqlite_path.as_posix()}"
