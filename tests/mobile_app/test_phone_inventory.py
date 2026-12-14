from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import importlib.util
from io import StringIO
import json
from pathlib import Path
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import select

from mobile_app.inventory import LocalInventory
from mobile_app.server import create_app
from services.database_tables import phone_intake_batches
from services.phone_inventory import PhoneInventoryRepository, normalize_purchase, IntakeConflict


HEADERS = {"X-Scan-Request": "1", "Origin": "http://localhost"}


def purchase(**kwargs):
    return {"request_id": str(uuid.uuid4()), "product_name": "Synthetic shoe", "style_code": "TEST-001",
            "size": "9W", "size_system": "US women", "item_type": "Footwear", "retailer": "Test retailer",
            "location": "Shelf A", "purchase_date": "2026-10-30", "price_paid": "94.00", "total_cost": "106.22",
            "currency": "CAD", "quantity": 1, "gtin": "0012345678905", **kwargs}


@pytest.fixture
def repository(tmp_path):
    repo = PhoneInventoryRepository(tmp_path / "phone.db")
    yield repo
    repo.engine.dispose()


def confirm(repo, body=None, ack=False):
    normalized = normalize_purchase(body or purchase())
    reviewed = repo.review(normalized)
    return repo.confirm(normalized, reviewed["snapshot"], acknowledge_duplicates=ack)


def test_batch_preserves_exact_costs_and_separate_ids_across_reopen(repository):
    body = purchase(quantity=3, price_paid="0.10", total_cost="0.13")
    before = repository.list_units()
    assert before == []
    ids, created = confirm(repository, body)
    assert created and ids == ["INV-000001", "INV-000002", "INV-000003"]
    assert all(u.total_cost == Decimal("0.13") for u in repository.list_units())
    reopened = PhoneInventoryRepository(repository.database_path)
    try:
        assert [u["inventory_id"] for u in reopened.phone_units()] == ids
        assert all(u["currency"] == "CAD" and u["retailer"] == "Test retailer" for u in reopened.phone_units())
        with reopened.engine.connect() as connection:
            batch = connection.execute(select(phone_intake_batches)).mappings().one()
        assert json.loads(batch["before_snapshot_json"]) == []
        assert [u["inventory_id"] for u in json.loads(batch["after_snapshot_json"])] == ids
        assert json.loads(batch["payload_json"])["total_cost"] == "0.13"
    finally:
        reopened.engine.dispose()


def test_duplicate_submission_and_lost_reply_reuse_original_ids(repository):
    body = normalize_purchase(purchase())
    review = repository.review(body)
    first = repository.confirm(body, review["snapshot"])
    assert repository.confirm(body, "outdated snapshot") == (first[0], False)
    assert len(repository.list_units()) == 1
    assert repository.review(body)["existing_ids"] == first[0]
    with pytest.raises(IntakeConflict, match="different details"):
        repository.review({**body, "total_cost": "100.00"})


def test_two_concurrent_retries_only_allocate_one_batch(repository):
    body = normalize_purchase(purchase(quantity=2))
    reviewed = repository.review(body)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: repository.confirm(body, reviewed["snapshot"]), range(2)))
    assert {tuple(result[0]) for result in results} == {("INV-000001", "INV-000002")}
    assert sorted(result[1] for result in results) == [False, True]


def test_same_barcode_can_be_additional_pairs_only_after_duplicate_review(repository):
    first, _ = confirm(repository)
    body = normalize_purchase(purchase(quantity=2))
    reviewed = repository.review(body)
    assert reviewed["possible_duplicates"] == first
    with pytest.raises(IntakeConflict, match="additional physical"):
        repository.confirm(body, reviewed["snapshot"])
    ids, _ = repository.confirm(body, reviewed["snapshot"], acknowledge_duplicates=True)
    assert ids == ["INV-000002", "INV-000003"]


def test_manual_style_and_size_normalization_requires_duplicate_acknowledgement(repository):
    first, _ = confirm(repository, purchase(style_code="ZZ0003-903", size="9.0", size_system="", gtin=""))
    body = normalize_purchase(purchase(style_code="zz0003903", size="9", size_system="", gtin=""))
    reviewed = repository.review(body)
    assert reviewed["possible_duplicates"] == first
    with pytest.raises(IntakeConflict, match="additional physical"):
        repository.confirm(body, reviewed["snapshot"])
    assert repository.confirm(body, reviewed["snapshot"], acknowledge_duplicates=True)[1]


@pytest.mark.parametrize("size,system", [("9W", ""), ("9Y", ""), ("9", "US women"), ("9", "US youth"), ("9", "EU")])
def test_duplicate_size_systems_do_not_merge(repository, size, system):
    confirm(repository, purchase(style_code="ZZ0003-903", size="9", size_system="", gtin=""))
    body = normalize_purchase(purchase(style_code="ZZ0003903", size=size, size_system=system, gtin=""))
    assert repository.review(body)["possible_duplicates"] == []


def test_snapshot_change_invalidates_review_without_writing(repository):
    body = normalize_purchase(purchase())
    reviewed = repository.review(body)
    confirm(repository, purchase(style_code="OTHER", gtin=""))
    with pytest.raises(IntakeConflict, match="changed since review"):
        repository.confirm(body, reviewed["snapshot"], acknowledge_duplicates=True)
    assert len(repository.list_units()) == 1


def test_failed_batch_rolls_back_units_ids_and_receipt(repository, monkeypatch):
    original = repository._insert_new_unit
    calls = 0
    def fail_second(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("synthetic failure")
        return original(*args)
    monkeypatch.setattr(repository, "_insert_new_unit", fail_second)
    with pytest.raises(RuntimeError):
        confirm(repository, purchase(quantity=2))
    assert repository.list_units() == []
    assert repository.phone_units() == []
    monkeypatch.setattr(repository, "_insert_new_unit", original)
    assert confirm(repository)[0] == ["INV-000001"]


def test_manual_intake_needs_no_barcode_or_stockx(repository):
    ids, _ = confirm(repository, purchase(gtin="", size="M", size_system="", item_type="Apparel"))
    unit = repository.get(ids[0])
    assert unit.stockx_product_id == "" and unit.size == "M"
    assert unit.purchase_date == "10/30/2026"


@pytest.mark.parametrize("overrides", [
    {"price_paid": None}, {"total_cost": None}, {"total_cost": ""}, {"total_cost": "0"},
    {"price_paid": "0"}, {"total_cost": "NaN"}, {"price_paid": "Infinity"},
    {"total_cost": 100}, {"total_cost": "1.234"}, {"total_cost": "-1"}, {"total_cost": "$100"},
    {"quantity": True}, {"quantity": 0}, {"quantity": 21}, {"quantity": 1.5}, {"quantity": "2"},
    {"currency": "USD"}, {"purchase_date": "10/30/2026"}, {"purchase_date": "2026-02-30"},
    {"product_name": "N/A"}, {"location": ""}, {"retailer": ""}, {"style_code": "-"},
    {"gtin": "0012345678906"}, {"stockx_product_id": str(uuid.uuid4())},
    {"request_id": ""}, {"extra": "field"},
])
def test_uncertain_invalid_and_missing_values_never_create_units(repository, overrides):
    with pytest.raises(ValueError):
        confirm(repository, purchase(**overrides))
    assert repository.list_units() == []


def test_review_is_read_only_and_confirm_token_binds_entire_purchase(repository):
    client = create_app(inventory=repository).test_client()
    body = purchase(quantity=2)
    reviewed = client.post("/api/intake/review", json=body, headers=HEADERS)
    assert reviewed.status_code == 200 and repository.list_units() == []
    assert reviewed.json["batch_total_cost"] == "212.44"
    request = {"purchase": reviewed.json["purchase"], "review_token": reviewed.json["review_token"], "acknowledge_duplicates": False}
    modified = {**request, "purchase": {**request["purchase"], "total_cost": "1.00"}}
    assert client.post("/api/intake/confirm", json=modified, headers=HEADERS).status_code == 409
    confirmed = client.post("/api/intake/confirm", json=request, headers=HEADERS)
    assert confirmed.status_code == 201
    assert client.post("/api/intake/confirm", json=request, headers=HEADERS).json["created"] is False
    second_device = create_app(inventory=repository).test_client()
    response = second_device.get("/api/inventory")
    assert [u["inventory_id"] for u in response.json["units"]] == confirmed.json["inventory_ids"]
    assert response.headers["Cache-Control"] == "no-store"
    restarted_review = second_device.post("/api/intake/review", json=body, headers=HEADERS)
    assert restarted_review.json["existing_ids"] == confirmed.json["inventory_ids"]


@pytest.mark.parametrize("headers", [{}, {"X-Scan-Request": "1", "Origin": "https://foreign.invalid"}, {"X-Scan-Request": "1", "Sec-Fetch-Site": "cross-site"}])
def test_intake_rejects_cross_origin_and_missing_custom_header(repository, headers):
    client = create_app(inventory=repository).test_client()
    assert client.post("/api/intake/review", json=purchase(), headers=headers).status_code == 403
    assert client.post("/api/intake/confirm", json={}, headers=headers).status_code == 403
    assert repository.list_units() == []


def test_invalid_or_restarted_review_token_cannot_write(repository):
    app = create_app(inventory=repository)
    client = app.test_client()
    reviewed = client.post("/api/intake/review", json=purchase(), headers=HEADERS).json
    body = {"purchase": reviewed["purchase"], "review_token": reviewed["review_token"], "acknowledge_duplicates": False}
    other = create_app(inventory=repository).test_client()
    assert other.post("/api/intake/confirm", json=body, headers=HEADERS).status_code == 409
    body["review_token"] = "forged"
    assert client.post("/api/intake/confirm", json=body, headers=HEADERS).status_code == 409
    assert repository.list_units() == []


def test_server_does_not_disclose_provider_errors(repository, monkeypatch):
    client = create_app(inventory=repository).test_client()
    monkeypatch.setattr(repository, "review", lambda *args: (_ for _ in ()).throw(RuntimeError("secret-marker")))
    result = client.post("/api/intake/review", json=purchase(), headers=HEADERS)
    assert result.status_code == 503 and b"secret-marker" not in result.data


def test_default_scanner_never_opens_a_database_and_inventory_is_disabled(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://production.invalid/live")
    client = create_app().test_client()
    assert client.get("/api/inventory").status_code == 503
    assert client.post("/api/intake/review", json=purchase(), headers=HEADERS).status_code == 503


def test_protected_preview_database_path_ignores_all_bot_database_settings(tmp_path, monkeypatch):
    from mobile_app import inventory
    path = tmp_path / "isolated.db"
    monkeypatch.setattr(inventory, "LOCAL_DATABASE", path)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://production.invalid/live")
    monkeypatch.setenv("INVENTORY_DATABASE_PATH", str(tmp_path / "bot.db"))
    local = LocalInventory()
    assert not path.exists()
    assert local.phone_units() == []
    assert path.exists() and not (tmp_path / "bot.db").exists()
    local.repository.engine.dispose()


def test_alembic_migration_sql_is_postgres_compatible():
    source = Path("migrations/versions/a4f72c9e013b_add_phone_intake_batches.py")
    spec = importlib.util.spec_from_file_location("phone_migration", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    output = StringIO()
    context = MigrationContext.configure(url="postgresql://", opts={"as_sql": True, "output_buffer": output})
    with Operations.context(context):
        module.upgrade()
    assert "CREATE TABLE phone_intake_batches" in output.getvalue()
    assert "PRIMARY KEY (request_id)" in output.getvalue()


def test_database_copy_preserves_phone_receipts_and_inventory(repository, tmp_path):
    from scripts.database_transfer import copy_rows, verify_copied_records
    confirm(repository, purchase(quantity=2))
    destination = PhoneInventoryRepository(tmp_path / "copy.db")
    try:
        with repository.engine.connect() as source, destination.engine.begin() as target:
            copy_rows(source, target)
            verify_copied_records(source, target, set())
        assert destination.phone_units() == repository.phone_units()
        with destination.engine.connect() as connection:
            assert len(connection.execute(select(phone_intake_batches)).all()) == 1
    finally:
        destination.engine.dispose()


@pytest.mark.parametrize("kind,size,system,name,expected", [
    ("Footwear", "6Y", "", "Brand ModelA (GS)", "5"),
    ("Footwear", "6.5Y", "", "Brand ModelA (GS)", "13"),
    ("Footwear", "7Y", "", "Brand ModelA (GS)", "13"),
    ("Footwear", "6", "", "Brand ModelA", "13"),
    ("Footwear", "6", "US youth", "Brand ModelA", "5"),
    ("Footwear", "6", "us m", "Brand ModelA (GS)", "5"),
    ("Footwear", "38", "EU", "Brand ModelA (GS)", "13"),
    ("Footwear", "13C", "", "Brand ModelA (TD)", "5"),
    ("Footwear", "5Y", "", "Brand Soccer Cleats", "13"),
    ("Footwear", "5Y", "", "Junior firm ground boots", "13"),
    ("Apparel", "L", "", "Brand Kids Hoodie", "5"),
    ("Apparel", "L", "", "Brand Hoodie", "13"),
    ("Apparel", "YM", "", "Brand Hoodie", "5"),
    ("Apparel", "3T", "", "Brand Hoodie", "5"),
])
def test_tax_autofill_requires_child_evidence_and_observes_youth_boundary(kind, size, system, name, expected):
    result = normalize_purchase(purchase(item_type=kind, size=size, size_system=system, product_name=name,
                                        price_paid="100.00", total_cost="", tax_mode="auto", cost_mode="auto"))
    assert result["tax_rate"] == expected
    assert result["total_cost"] == ("105.00" if expected == "5" else "113.00")
    assert normalize_purchase(result) == result


def test_tax_selector_and_receipt_cost_override_are_distinct_and_exact(repository):
    gst = normalize_purchase(purchase(size="7Y", price_paid="69.98", tax_mode="gst", cost_mode="auto"))
    assert gst["tax_amount"] == "3.50" and gst["total_cost"] == "73.48"
    manual = normalize_purchase(purchase(size="5Y", price_paid="100.00", total_cost="106.01",
                                         tax_mode="auto", cost_mode="manual", receipt_reference="ORDER-0000123"))
    assert manual["tax_rate"] == "5" and manual["total_cost"] == "106.01"
    ids, _ = confirm(repository, manual)
    assert repository.get(ids[0]).receipt_reference == "ORDER-0000123"
    assert repository.get(ids[0]).total_cost == Decimal("106.01")
    assert repository.phone_units()[0]["receipt_reference"] == "ORDER-0000123"


def test_sources_combine_cached_sheet_values_and_current_db_without_live_calls(repository):
    confirm(repository, purchase(location="LOCAL SOURCE"))
    client = create_app(inventory=repository, purchase_sources=lambda: ["S1", "S3", "S1"]).test_client()
    assert client.get("/api/inventory").json["purchase_sources"] == ["S1", "S2", "S3", "LOCAL SOURCE", "S4", "S5", "S6", "S7"]


def test_source_frequency_uses_historical_and_current_units_with_alphabetical_ties(repository):
    confirm(repository, purchase(location="S7", quantity=2))
    cached = {"S6": 10, "S7": 9, "S4": 2, "S5": 2}
    client = create_app(inventory=repository, purchase_sources=lambda: cached).test_client()
    assert client.get("/api/inventory").json["purchase_sources"] == ["S1", "S2", "S3", "S7", "S6", "S4", "S5"]


def test_cached_sources_rank_by_count_and_accept_older_labels_only_cache(tmp_path, monkeypatch):
    from mobile_app import purchase_sources
    cache = tmp_path / "sources.json"
    monkeypatch.setattr(purchase_sources, "CACHE_PATH", cache)
    cache.write_text(json.dumps({"sources": ["S4", "S6", "S5"], "counts": {"S4": 2, "S6": 10, "S5": 9}}))
    assert purchase_sources.cached_purchase_sources() == ["S1", "S2", "S3", "S6", "S5", "S4", "S7"]
    cache.write_text(json.dumps({"sources": ["S1", "S2"]}))
    assert set(purchase_sources.cached_purchase_sources()) == {"S1", "S2", "S3", "S4", "S5", "S6", "S7"}


@pytest.mark.parametrize("method", ["local", "alembic"])
def test_reference_migration_preserves_old_phone_batch_reference(repository, monkeypatch, method):
    from alembic import command
    from alembic.config import Config
    import sqlite3
    from services import database_schema
    ids, _ = confirm(repository, purchase(receipt_reference="000001-RECEIPT"))
    before = repository.list_units()
    repository.engine.dispose()
    # Emulate the previous v7 schema in this disposable fixture only.
    with sqlite3.connect(repository.database_path) as connection:
        connection.execute("DROP TABLE repricer_control_changes")
        connection.execute("DROP TABLE repricer_app_controls")
        connection.execute("DROP TABLE app_shipments")
        connection.execute("DROP TABLE packing_items")
        connection.execute("DROP TABLE packing_cartons")
        connection.execute("DROP TABLE app_sale_items")
        connection.execute("DROP TABLE app_sales")
        connection.execute("DROP TABLE source_scan_history")
        connection.execute("DROP TABLE push_deliveries")
        connection.execute("DROP TABLE activity_events")
        connection.execute("DROP TABLE app_job_runs")
        connection.execute("DROP TABLE push_subscriptions")
        connection.execute("ALTER TABLE inventory_units DROP COLUMN receipt_reference")
        connection.execute("DROP INDEX inventory_units_app_request_id_idx")
        for name in ("app_request_id", "app_request_fingerprint"):
            connection.execute(f"ALTER TABLE inventory_units DROP COLUMN {name}")
        connection.execute("ALTER TABLE inventory_units RENAME COLUMN source_message_id TO discord_message_id")
        connection.execute("ALTER TABLE label_scans RENAME COLUMN source_message_id TO discord_message_id")
        connection.execute("ALTER TABLE label_scans RENAME COLUMN source_attachment_id TO discord_attachment_id")
        connection.execute("ALTER TABLE repricer_runs DROP COLUMN mode")
        for name in ("live_status", "live_operation_id", "live_checked_at", "live_note"):
            connection.execute(f"ALTER TABLE repricer_decisions DROP COLUMN {name}")
        connection.execute("PRAGMA user_version = 7")
    if method == "local":
        monkeypatch.delitem(database_schema._initialized_files, repository.database_path.resolve(), raising=False)
        upgraded = PhoneInventoryRepository(repository.database_path)
    else:
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{repository.database_path.resolve().as_posix()}")
        config = Config()
        config.set_main_option("script_location", str(Path("migrations").resolve()))
        command.stamp(config, "a4f72c9e013b")
        command.upgrade(config, "head")
        # Alembic does not set the bot's local user_version; avoid initializing
        # it again here and inspect using the already-created engine.
        upgraded = repository
    try:
        assert upgraded.get(ids[0]).receipt_reference == "000001-RECEIPT"
        assert upgraded.list_units() == before
    finally:
        upgraded.engine.dispose()
