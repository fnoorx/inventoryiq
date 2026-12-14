from concurrent.futures import ThreadPoolExecutor
import os
import threading

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from services.database import create_engine_for_url
from services.database_tables import inventory_id_sequence, inventory_units
from services.inventory_repository import InventoryRepository, InventoryUnitInput
from services.label_scan_repository import (
    LabelScanRepository,
    SCAN_CONFIRMED,
    SCAN_VERIFIED,
)
from services.processed_order_repository import ProcessedOrderRepository


POSTGRES_URL = os.getenv("TEST_POSTGRES_DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="TEST_POSTGRES_DATABASE_URL is not configured",
)


@pytest.fixture(autouse=True)
def empty_postgres(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", POSTGRES_URL)
    engine = create_engine_for_url(POSTGRES_URL)

    with engine.begin() as connection:
        connection.execute(
            text(
                "TRUNCATE carton_shipments, app_shipments, app_sale_items, app_sales, packing_items, packing_cartons, label_scans, inventory_audit, inventory_units, "
                "inventory_id_sequence, processed_stockx_orders RESTART IDENTITY"
            )
        )

    yield

    with engine.begin() as connection:
        connection.execute(
            text(
                "TRUNCATE carton_shipments, app_shipments, app_sale_items, app_sales, packing_items, packing_cartons, label_scans, inventory_audit, inventory_units, "
                "inventory_id_sequence, processed_stockx_orders RESTART IDENTITY"
            )
        )

    engine.dispose()


def inventory_values(location: str | None = "S1") -> InventoryUnitInput:
    return InventoryUnitInput(
        location=location,
        purchase_date="2026-09-06",
        item_type="Footwear",
        style_code="TEST-001",
        product_name="Test Shoe",
        size="10",
        price_paid=100,
    )


def test_inventory_contract_and_imported_sequence():
    repository = InventoryRepository()

    first, created = repository.create_unit(
        inventory_values(),
        source_message_id="message-1",
    )
    repeated, repeated_created = repository.create_unit(
        inventory_values(),
        source_message_id="message-1",
    )
    imported, imported_created = repository.import_unit(
        "INV-000100",
        inventory_values(),
        sheet_row=20,
    )
    following, _ = repository.create_unit(
        inventory_values(),
        source_message_id="message-2",
    )

    assert created is True
    assert first.inventory_id == "INV-000001"
    assert repeated_created is False
    assert repeated.inventory_id == first.inventory_id
    assert imported_created is True
    assert imported.inventory_id == "INV-000100"
    assert following.inventory_id == "INV-000101"


def test_label_scan_contract():
    repository = LabelScanRepository()

    scan, created = repository.create_or_get(
        source_message_id="message-1",
        source_attachment_id="attachment-1",
        image_sha256="a" * 64,
        supplied_price=100,
        location="S1",
        purchase_date="2026-09-06",
    )
    repeated, repeated_created = repository.create_or_get(
        source_message_id="message-2",
        source_attachment_id="attachment-2",
        image_sha256="a" * 64,
        supplied_price=None,
        location="S1",
        purchase_date="2026-09-06",
    )
    analyzed = repository.save_analysis(
        scan.scan_id,
        state=SCAN_VERIFIED,
        barcode_results=[],
        raw_vision=None,
        normalized_extraction={"style_code": "TEST-001"},
        market_data=None,
        validation_status=SCAN_VERIFIED,
        warnings=[],
    )
    confirmed = repository.mark_confirmed(scan.scan_id, "INV-000001")

    assert created is True
    assert repeated_created is False
    assert repeated.scan_id == scan.scan_id
    assert analyzed.state == SCAN_VERIFIED
    assert confirmed.state == SCAN_CONFIRMED
    assert confirmed.linked_inventory_id == "INV-000001"


def test_processed_order_contract():
    repository = ProcessedOrderRepository()

    assert repository.add("order-1") is True
    assert repository.add("order-1") is False
    assert repository.list_order_numbers() == {"order-1"}
    assert repository.list_order_numbers({"other"}) == set()


def test_inventory_sync_queries():
    repository = InventoryRepository()
    unit, _ = repository.import_unit("INV-000001", inventory_values(), sheet_row=42)
    assert repository.synced_sheet_rows() == {unit.inventory_id: 42}
    assert repository.list_units_without_order() == [unit]
    assert repository.list_listing_candidates(set()) == [unit]
    assert repository.record_sale_order(unit.inventory_id, "linked")
    assert repository.recorded_orders({"other", "linked"}) == {"linked"}
    assert repository.list_units_without_order() == []
    assert repository.sheet_links() == [(unit.inventory_id, None, "linked")]
    assert repository.list_pending_fields() == []
    repository.add_sheet_pending(unit.inventory_id, ["order_number"])
    assert repository.list_pending_fields() == [repository.get(unit.inventory_id)]


def test_failed_inventory_insert_rolls_back_related_rows():
    repository = InventoryRepository()

    with pytest.raises(IntegrityError):
        repository.create_unit(
            inventory_values(location=None),
            source_message_id="failure",
        )

    with repository.engine.connect() as connection:
        allocation_count = connection.execute(
            select(func.count()).select_from(inventory_id_sequence)
        ).scalar_one()
        inventory_count = connection.execute(
            select(func.count()).select_from(inventory_units)
        ).scalar_one()

    following, _ = repository.create_unit(
        inventory_values(),
        source_message_id="success",
    )

    assert allocation_count == 0
    assert inventory_count == 0
    assert following.inventory_id == "INV-000002"


def _run_concurrently(count, action):
    barrier = threading.Barrier(count)

    def run(index):
        barrier.wait()
        return action(index)

    with ThreadPoolExecutor(max_workers=count) as executor:
        return list(executor.map(run, range(count)))


def test_concurrent_create_unit_returns_existing_unit():
    repositories = [InventoryRepository() for _ in range(4)]

    results = _run_concurrently(
        4,
        lambda i: repositories[i].create_unit(
            inventory_values(), source_message_id="same-message"
        ),
    )

    assert sorted(created for _, created in results) == [False, False, False, True]
    assert len({unit.inventory_id for unit, _ in results}) == 1


def test_concurrent_import_of_same_id_returns_existing_unit():
    repositories = [InventoryRepository() for _ in range(4)]

    results = _run_concurrently(
        4,
        lambda i: repositories[i].import_unit(
            "INV-000007", inventory_values(), sheet_row=2
        ),
    )

    assert sorted(created for _, created in results) == [False, False, False, True]


def test_concurrent_processed_order_add_reports_one_insert():
    repositories = [ProcessedOrderRepository() for _ in range(4)]

    results = _run_concurrently(4, lambda i: repositories[i].add("order-1"))

    assert sorted(results) == [False, False, False, True]


def test_concurrent_label_scans_return_one_draft():
    repositories = [LabelScanRepository() for _ in range(4)]

    results = _run_concurrently(
        4,
        lambda i: repositories[i].create_or_get(
            source_message_id="message-1",
            source_attachment_id=f"attachment-{i}",
            image_sha256="c" * 64,
            supplied_price=None,
            location="S1",
            purchase_date="2026-09-30",
        ),
    )

    assert sorted(created for _, created in results) == [False, False, False, True]
    assert len({scan.scan_id for scan, _ in results}) == 1


def test_removed_unit_id_is_never_reused():
    from services.inventory_repository import FieldChange

    repository = InventoryRepository()
    first, _ = repository.create_unit(inventory_values(), source_message_id="remove-1")
    repository.apply_field_changes({first.inventory_id: [FieldChange("size", "10", "11")]}, source="sheet")

    repository.delete_unit(first.inventory_id)
    following, _ = repository.create_unit(inventory_values(), source_message_id="remove-2")

    assert repository.get(first.inventory_id) is None
    assert repository.list_audit(first.inventory_id) == []
    assert following.inventory_id != first.inventory_id
    with pytest.raises(ValueError, match="already allocated"):
        repository.import_unit(first.inventory_id, inventory_values(), sheet_row=9)


def test_app_request_ids_are_exactly_once_under_concurrency():
    from uuid import uuid4

    from services.inventory_repository import AppRequestConflict

    repository = InventoryRepository()
    request_id = uuid4().hex
    barrier = threading.Barrier(4)

    def create(_):
        barrier.wait()
        return repository.create_unit(inventory_values(), app_request_id=request_id)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(create, range(4)))
    assert sorted(created for _, created in results) == [False, False, False, True]
    assert len({unit.inventory_id for unit, _ in results}) == 1
    with pytest.raises(AppRequestConflict):
        repository.create_unit(inventory_values("S2"), app_request_id=request_id)


def test_only_one_unreleased_app_sale_item_per_unit():
    unit, _ = InventoryRepository().create_unit(inventory_values(), source_message_id="sale-1")
    engine = create_engine_for_url(POSTGRES_URL)
    sale = ("INSERT INTO app_sales (sale_id, request_id, owner, channel, state, sold_at, item_price, "
            "mirror_state, review_fingerprint, old_values_json, created_at) VALUES "
            "(:sale_id, :sale_id, 'owner', 'direct', :state, 's', '2.00', 'synced', 'f', '{}', 'c')")
    item = "INSERT INTO app_sale_items (sale_id, inventory_id, released_at) VALUES (:sale_id, :unit, :released)"
    try:
        with engine.begin() as connection:
            for sale_id, state, released in (("s1", "cancelled", "c"), ("s2", "sold", None)):
                connection.execute(text(sale), {"sale_id": sale_id, "state": state})
                connection.execute(text(item), {"sale_id": sale_id, "unit": unit.inventory_id,
                                                "released": released})
        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(text(sale), {"sale_id": "s3", "state": "sold"})
            connection.execute(text(item), {"sale_id": "s3", "unit": unit.inventory_id, "released": None})
    finally:
        engine.dispose()
