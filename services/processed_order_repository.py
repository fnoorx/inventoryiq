import os
from pathlib import Path

from sqlalchemy import select

from services.database import create_database_engine, insert_ignoring_conflicts
from services.database_schema import ensure_database_schema
from services.database_tables import processed_stockx_orders
from services.inventory_repository import resolve_database_path


class ProcessedOrderRepository:
    def __init__(self, database_path: str | Path | None = None):
        self.database_path = resolve_database_path(database_path)

        if database_path is not None or not os.getenv("DATABASE_URL", "").strip():
            ensure_database_schema(self.database_path)

        self.engine = create_database_engine(database_path=database_path)

    def list_order_numbers(self, numbers: set[str] | None = None) -> set[str]:
        column = processed_stockx_orders.c.order_number
        statement = select(column)
        if numbers is not None:
            statement = statement.where(column.in_(numbers))
        with self.engine.connect() as connection:
            return set(connection.scalars(statement))

    def add(self, order_number: str) -> bool:
        normalized_number = str(order_number).strip()
        if not normalized_number:
            raise ValueError("Order number is required")

        with self.engine.begin() as connection:
            inserted = connection.execute(
                insert_ignoring_conflicts(connection, processed_stockx_orders).values(
                    order_number=normalized_number
                )
            ).first()

        return inserted is not None
