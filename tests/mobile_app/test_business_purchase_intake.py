"""Live business purchase intake (replaces purchase intake) with synthetic data and fake Sheets only.

SQLite tests use a temporary database; the PostgreSQL test uses the local
Docker test database from TEST_POSTGRES_DATABASE_URL. No Google, StockX, AWS
or production database access.
"""

import json
import os
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from mobile_app.business_auth import protect_business
from mobile_app.business_purchase_intake import BusinessPurchaseIntake, sheet_duplicate_evidence
from mobile_app.server import create_app
from services.database_tables import inventory_units, phone_intake_batches
from services.inventory_jobs import exclusive
from services.inventory_repository import InventoryRepository, InventoryUnitInput
from services.inventory_service import retry_inventory_sheet_sync
from services.phone_inventory import IntakeConflict, normalize_batch, normalize_purchase
from tests.services.test_inventory_identity import FakeInventorySheet, inventory_header

ORIGIN = "https://inventory.example.test"
HEADERS = {"Origin": ORIGIN, "X-Scan-Request": "1"}
SALES_HEADER = inventory_header(with_id=True) + ["Receipt Reference"]
OTHER_HEADER = ["Buyer", "DOP", "DOS", "Platform", "Style Code", "Size", "Payout"]
HOLD_HEADER = ["DATE", "TYPE", "ITEM", "PRICE PAID", "TOTAL"]


def purchase(**changes):
    body = {"request_id": str(uuid4()), "product_name": "Synthetic Runner", "style_code": "SYN-001",
            "size": "10", "size_system": "", "item_type": "Footwear", "retailer": "S1", "location": "S1",
            "purchase_date": "2026-11-16", "price_paid": "100.00", "total_cost": "113.00",
            "currency": "CAD", "quantity": 1, "gtin": "", "stockx_product_id": "", "stockx_variant_id": "",
            "receipt_reference": ""}
    body.update(changes)
    return body


class World:
    """One shared engine, a fake Sales worksheet and copied ID-less tabs."""

    def __init__(self, engine, *, other=None, hold=None):
        self.engine = engine
        self.sheet = FakeInventorySheet([SALES_HEADER])
        self.other = [OTHER_HEADER] + (other or [])
        self.hold = [HOLD_HEADER] + (hold or [])
        self.reads = 0
        self.sheet_error = None
        self.intake = BusinessPurchaseIntake(engine=engine, sheet_factory=self.open_sheet,
                                             tab_reader=self.read_tabs)

    def open_sheet(self):
        if self.sheet_error:
            raise self.sheet_error
        return self.sheet

    def read_tabs(self):
        self.reads += 1
        text_rows = [[str(cell) for cell in row] for row in self.sheet.get_all_values()]
        return {"Sales": text_rows, "Sales by Other": self.other, "ITEMS ON HOLD": self.hold}

    def review_confirm(self, body, *, acknowledge=False):
        normalized = normalize_purchase(body)
        review = self.intake.review(normalized)
        return review, self.intake.confirm(normalized, review["snapshot"], acknowledge_duplicates=acknowledge)

    def sheet_ids(self):
        column = SALES_HEADER.index("Inventory ID")
        return [row[column] for row in self.sheet.rows[1:] if len(row) > column and row[column]]


@pytest.fixture
def world(tmp_path):
    return World(InventoryRepository(tmp_path / "business.sqlite3").engine)


def test_construction_reads_nothing(tmp_path):
    calls = []
    BusinessPurchaseIntake(engine=InventoryRepository(tmp_path / "b.sqlite3").engine,
                           sheet_factory=lambda: calls.append("sheet"), tab_reader=lambda: calls.append("tabs"))
    assert calls == []
    with pytest.raises(ValueError):
        BusinessPurchaseIntake(engine=None, sheet_factory=lambda: None, tab_reader=lambda: None)


def test_one_and_n_units_get_consecutive_ids_batch_snapshots_and_sheet_rows(world):
    _, (first, created) = world.review_confirm(purchase())
    assert created and first == ["INV-000001"]
    _, (many, created) = world.review_confirm(purchase(style_code="SYN-002", quantity=3, total_cost="105.00"),
                                              acknowledge=False)
    assert created and many == ["INV-000002", "INV-000003", "INV-000004"]
    assert world.sheet_ids() == ["INV-000001", "INV-000002", "INV-000003", "INV-000004"]
    repository = world.intake.repository
    assert all(repository.get(i).sheet_sync_status == "synced" for i in first + many)
    assert all(repository.get(i).status == "Inventory" for i in first + many)
    reference = SALES_HEADER.index("Receipt Reference")
    total = SALES_HEADER.index(" Total Cost ")
    assert world.sheet.rows[1][reference] == ""
    # purchase intake's rule: a reviewed 5%/receipt total (105.00 on 100.00) is written explicitly.
    assert float(world.sheet.rows[2][total]) == 105.0
    with world.engine.connect() as connection:
        batches = connection.execute(select(phone_intake_batches)).mappings().all()
    assert len(batches) == 2
    batch = next(b for b in batches if json.loads(b["inventory_ids_json"]) == many)
    assert [row["inventory_id"] for row in json.loads(batch["before_snapshot_json"])] == ["INV-000001"]
    assert [row["inventory_id"] for row in json.loads(batch["after_snapshot_json"])] == ["INV-000001", *many]


def test_retry_returns_the_same_ids_and_changed_details_conflict(world):
    body = purchase(quantity=2)
    _, (ids, created) = world.review_confirm(body)
    assert created
    review = world.intake.review(normalize_purchase(body))
    assert review["existing_ids"] == ids
    assert world.intake.confirm(normalize_purchase(body), review["snapshot"]) == (ids, False)
    # A stale token from before the save still returns the original IDs.
    assert world.intake.confirm(normalize_purchase(body), "stale:digest") == (ids, False)
    assert len(world.sheet_ids()) == 2
    with pytest.raises(IntakeConflict, match="different details"):
        world.intake.review(normalize_purchase({**body, "price_paid": "101.00", "total_cost": "114.13"}))


def test_stale_inventory_or_sheet_requires_a_new_review(world):
    body = normalize_purchase(purchase(style_code="NEWSTYLE-1"))
    review = world.intake.review(body)
    InventoryRepository.create_unit(world.intake.repository, InventoryUnitInput(
        location="S2", purchase_date="11/16/2026", item_type="Footwear", style_code="OTHER",
        product_name="Other", size="9", price_paid=50), source_message_id="m-1")
    with pytest.raises(IntakeConflict, match="Inventory changed"):
        world.intake.confirm(body, review["snapshot"])
    review = world.intake.review(body)
    world.hold.append(["11/16/2026", "Footwear", "Hold NEWSTYLE-1 for buyer", "100", "113"])
    with pytest.raises(IntakeConflict, match="Sheet changed"):
        world.intake.confirm(body, review["snapshot"], acknowledge_duplicates=True)
    review = world.intake.review(body)
    assert world.intake.confirm(body, review["snapshot"], acknowledge_duplicates=True)[1] is True
    with world.engine.connect() as connection:
        assert len(connection.execute(select(inventory_units)).all()) == 2


def test_duplicate_evidence_from_database_and_every_tab(world):
    InventoryRepository.create_unit(world.intake.repository, InventoryUnitInput(
        location="S1", purchase_date="11/01/2026", item_type="Footwear", style_code="DUP-100",
        product_name="Dup", size="10", price_paid=100), source_message_id="db-unit")
    sales_row = [""] * len(SALES_HEADER)
    for name, value in (("Style Code", "DUP100"), ("Size", "10"), ("Inventory ID", "INV-000777")):
        sales_row[SALES_HEADER.index(name)] = value
    world.sheet.rows.append(sales_row)
    world.other.append(["Buyer", "1/2/2026", "1/9/2026", "Direct", "dup-100", "10", "150"])
    world.other.append(["Buyer", "1/2/2026", "1/9/2026", "Direct", "DUP-100", "11", "150"])  # other size
    world.hold.append(["1/3/2026", "Footwear", "ModelD DUP-100 sz 10", "100", "113"])
    world.hold.append(["1/3/2026", "Footwear", "Unrelated pair", "100", "113"])
    body = normalize_purchase(purchase(style_code="DUP-100"))
    review = world.intake.review(body)
    assert review["possible_duplicates"] == ["INV-000001", "INV-000777"]
    evidence = review["sheet_evidence"]
    assert len(evidence) == 3
    assert evidence[0].startswith("Sales INV-000777:")
    assert evidence[1].startswith("Sales by Other row 2:")
    assert evidence[2].startswith("ITEMS ON HOLD row 2 (style only")
    assert review["mode"] == "business"
    with pytest.raises(IntakeConflict, match="additional physical units"):
        world.intake.confirm(body, review["snapshot"])
    ids, created = world.intake.confirm(body, review["snapshot"], acknowledge_duplicates=True)
    assert created and ids == ["INV-000002"]


def test_sheet_only_evidence_still_needs_acknowledgement(world):
    world.hold.append(["1/3/2026", "Footwear", "HOLD-12345 size 10", "100", "113"])
    body = normalize_purchase(purchase(style_code="HOLD-12345"))
    review = world.intake.review(body)
    assert review["possible_duplicates"] == [] and len(review["sheet_evidence"]) == 1
    with pytest.raises(IntakeConflict):
        world.intake.confirm(body, review["snapshot"])


@pytest.mark.parametrize("missing", ["", "N/A", "-"])
def test_missing_sheet_size_is_uncertain_evidence_bound_to_review(world, missing):
    sales_row = [""] * len(SALES_HEADER)
    for name, value in (("Style Code", "DUP100"), ("Size", missing), ("Inventory ID", "INV-000777")):
        sales_row[SALES_HEADER.index(name)] = value
    world.sheet.rows.append(sales_row)
    world.other.append(["Buyer", "", "", "Direct", "DUP-100", missing, ""])
    body = normalize_purchase(purchase(style_code="DUP-100"))
    review = world.intake.review(body)
    assert review["possible_duplicates"] == []
    assert len(review["sheet_evidence"]) == 2
    assert all("style only; size unavailable" in item for item in review["sheet_evidence"])
    with pytest.raises(IntakeConflict, match="additional physical"):
        world.intake.confirm(body, review["snapshot"])
    world.other[-1][-1] = "changed evidence"
    with pytest.raises(IntakeConflict, match="Sheet changed"):
        world.intake.confirm(body, review["snapshot"], acknowledge_duplicates=True)
    reviewed_again = world.intake.review(body)
    assert world.intake.confirm(body, reviewed_again["snapshot"], acknowledge_duplicates=True)[1]


def test_unreadable_sheet_blocks_review_without_leaking_details(world, caplog):
    world.read_tabs = None
    world.intake.tab_reader = lambda: (_ for _ in ()).throw(RuntimeError("token=secret-value"))
    with pytest.raises(IntakeConflict, match="Could not read the Google Sheet"):
        world.intake.review(normalize_purchase(purchase()))
    assert "secret-value" not in caplog.text
    with pytest.raises(ValueError):
        sheet_duplicate_evidence(normalize_purchase(purchase()), {"Sales": [SALES_HEADER]})


def test_sheet_failure_leaves_the_unit_saved_and_pending_then_retry_succeeds(world):
    world.sheet.fail_batch_before_apply = True
    _, (ids, created) = world.review_confirm(purchase())
    repository = world.intake.repository
    assert created and repository.get(ids[0]).sheet_sync_status != "synced"
    assert world.sheet_ids() == []
    world.sheet.fail_batch_before_apply = False
    # The existing business Sheet retry (Sheet retry) completes it.
    results = retry_inventory_sheet_sync(ids[0], sheet=world.sheet, repository=repository)
    assert results[0].sheet_synced and world.sheet_ids() == ids
    assert repository.get(ids[0]).sheet_sync_status == "synced"


def test_unopenable_sheet_keeps_units_and_a_same_request_retry_finishes_the_mirror(world):
    world.sheet_error = RuntimeError("Google is down")
    body = purchase(quantity=2)
    _, (ids, created) = world.review_confirm(body)
    assert created and all(world.intake.repository.get(i).sheet_sync_status != "synced" for i in ids)
    assert all("down" not in (world.intake.repository.get(i).sheet_sync_error or "") for i in ids)
    world.sheet_error = None
    review = world.intake.review(normalize_purchase(body))
    assert world.intake.confirm(normalize_purchase(body), review["snapshot"]) == (ids, False)
    assert world.sheet_ids() == ids


def test_confirm_reports_busy_instead_of_waiting_for_another_inventory_job(world):
    body = normalize_purchase(purchase())
    review = world.intake.review(body)
    started, release = threading.Event(), threading.Event()

    def hold():
        with exclusive("the daily sync"):
            started.set()
            release.wait(10)

    thread = threading.Thread(target=hold)
    thread.start()
    started.wait(5)
    try:
        with pytest.raises(IntakeConflict, match="Busy: the daily sync"):
            world.intake.confirm(body, review["snapshot"])
    finally:
        release.set()
        thread.join(5)
    assert world.intake.confirm(body, review["snapshot"])[1] is True


# ----- routes and gate --------------------------------------------------------

def business_app(intake=None):
    app = create_app(inventory_mode="business_readonly", business_intake=intake)
    protect_business(app, origin=ORIGIN, issuer="https://cognito-idp.ca-central-1.amazonaws.com/ca-central-1_Test123",
                     client_id="testclient123", allowed_emails=["owner@example.test"],
                     session_key="synthetic-key-" * 8)
    client = app.test_client()
    with client.session_transaction(base_url=ORIGIN) as state:
        state["business_user"], state["business_until"] = "owner-sub", int(time.time()) + 3600
    return app, client


def test_without_handoff_approval_business_intake_stays_403():
    _, client = business_app()
    assert client.post("/api/intake/review", base_url=ORIGIN, headers=HEADERS, json=purchase()).status_code == 403
    assert client.post("/api/intake/confirm", base_url=ORIGIN, headers=HEADERS, json={}).status_code == 403
    assert client.get("/api/intake/config", base_url=ORIGIN, headers=HEADERS).status_code == 403
    assert client.get("/inventory", base_url=ORIGIN).location == "/stock"
    assert client.get("/", base_url=ORIGIN).location == "/stock"
    assert client.get("/batch", base_url=ORIGIN).status_code == 404
    for action in ("review", "confirm", "sizes"):
        assert client.post(f"/api/intake/batch/{action}", base_url=ORIGIN, headers=HEADERS, json={}).status_code == 403


def test_business_routes_use_the_same_review_confirm_api(world):
    app, client = business_app(world.intake)
    assert client.get("/", base_url=ORIGIN).status_code == 200
    assert client.get("/inventory", base_url=ORIGIN).status_code == 200
    assert client.get("/api/intake/config", base_url=ORIGIN, headers=HEADERS).get_json() == {
        "enabled": True, "mode": "business"}
    listing = client.get("/api/inventory", base_url=ORIGIN, headers=HEADERS).get_json()
    assert listing["mode"] == "business" and listing["csrf_token"]
    body = purchase(quantity=2)
    review = client.post("/api/intake/review", base_url=ORIGIN, headers=HEADERS, json=body)
    assert review.status_code == 200
    reviewed = review.get_json()
    assert reviewed["mode"] == "business" and reviewed["csrf_token"] == listing["csrf_token"]
    assert "snapshot" not in reviewed and reviewed["sheet_evidence"] == []
    confirm_body = {"purchase": reviewed["purchase"], "review_token": reviewed["review_token"],
                    "acknowledge_duplicates": False}
    # Writes need the configured origin and the session token.
    assert client.post("/api/intake/confirm", base_url=ORIGIN, headers=HEADERS, json=confirm_body).status_code == 403
    assert client.post("/api/intake/confirm", base_url=ORIGIN, json=confirm_body, headers={
        "Origin": "https://evil.example", "X-Scan-Request": "1",
        "X-CSRF-Token": listing["csrf_token"]}).status_code == 403
    write = {**HEADERS, "X-CSRF-Token": listing["csrf_token"]}
    saved = client.post("/api/intake/confirm", base_url=ORIGIN, headers=write, json=confirm_body)
    assert saved.status_code == 201
    assert saved.get_json() == {"inventory_ids": ["INV-000001", "INV-000002"], "created": True, "mode": "business",
                                "sheet": [{"inventory_id": "INV-000001", "sheet_sync_status": "synced"},
                                          {"inventory_id": "INV-000002", "sheet_sync_status": "synced"}]}
    again = client.post("/api/intake/confirm", base_url=ORIGIN, headers=write, json=confirm_body)
    assert again.status_code == 200 and again.get_json()["created"] is False
    changed = {**confirm_body, "purchase": {**reviewed["purchase"], "quantity": 3}}
    assert client.post("/api/intake/confirm", base_url=ORIGIN, headers=write, json=changed).status_code in {400, 409}
    unsigned = app.test_client()
    assert unsigned.post("/api/intake/review", base_url=ORIGIN, headers=HEADERS, json=body).status_code == 401


def test_business_intake_requires_business_mode_and_its_controller(world):
    with pytest.raises(ValueError, match="business sign-in mode"):
        create_app(business_intake=world.intake)
    with pytest.raises(ValueError, match="business sign-in mode"):
        create_app(inventory_mode="business_readonly", business_intake=object())
    # Without the sign-in configuration the controller is never reachable.
    plain = create_app(inventory_mode="business_readonly", business_intake=world.intake).test_client()
    assert plain.post("/api/intake/review", headers={"X-Scan-Request": "1"}, json=purchase()).status_code == 401


def test_start_business_app_injects_intake_only_from_its_factory(monkeypatch):
    from unittest.mock import Mock
    from services import credentials, database
    from mobile_app import server
    from mobile_app.business import start_business_app
    from tests.mobile_app.test_business_runtime import settings
    import waitress

    settings(monkeypatch)
    engine = SimpleNamespace(dispose=Mock())
    monkeypatch.setattr(database, "create_engine_for_url", lambda _: engine)
    monkeypatch.setattr(credentials, "_read_secret", lambda _: {"session_key": "synthetic-key-" * 8})
    captured = []
    original = server.create_app
    monkeypatch.setattr(server, "create_app", lambda **kwargs: (captured.append(kwargs), original(**kwargs))[1])
    monkeypatch.setattr(waitress, "create_server", lambda *_, **__: SimpleNamespace(
        run=lambda: None, close=lambda: None, asyncore=SimpleNamespace(close_all=lambda **_: None), _map={},
        task_dispatcher=SimpleNamespace(shutdown=lambda: None)))
    start_business_app().close()
    assert captured[0]["business_intake"] is None
    reads = []
    factory = lambda e: BusinessPurchaseIntake(engine=e, sheet_factory=lambda: reads.append("sheet"),
                                               tab_reader=lambda: reads.append("tabs"))
    runtime = start_business_app(business_purchase_intake_factory=factory)
    try:
        assert captured[1]["business_intake"].engine is engine and reads == []
    finally:
        runtime.close()
    with pytest.raises(ValueError, match="shared PostgreSQL engine"):
        start_business_app(business_purchase_intake_factory=lambda e: BusinessPurchaseIntake(
            engine=SimpleNamespace(), sheet_factory=lambda: None, tab_reader=lambda: None))


def test_runner_requires_a_handoff_that_approves_purchases(monkeypatch):
    from mobile_app.production_business_runtime import ProductionJobHandoff
    from mobile_app.production_job_callbacks import BusinessJobServices
    from mobile_app.runner import run
    from tests.mobile_app.test_runner import settings

    settings(monkeypatch)
    factory = lambda engine: None
    for handoff in (None, ProductionJobHandoff(old_owner_stopped=True, jobs_to_start=frozenset({"inventory_daily"}))):
        with pytest.raises(ValueError, match="approving it"):
            run(threading.Event(), load_credentials_fn=lambda: pytest.fail("no credentials"),
                start_business_app_fn=lambda **_: None, production_handoff=handoff,
                business_purchase_intake_factory=factory)
    monkeypatch.setenv("INVENTORYIQ_JOBS_ENABLED", "1")
    monkeypatch.setenv("INVENTORYIQ_JOBS_SCOPE", "production_prepared")
    monkeypatch.setattr("mobile_app.production_business_runtime.build_prepared_job_runtime",
                        lambda *_a, **_k: SimpleNamespace(start=lambda: None, close=lambda: None))
    seen = {}
    stopped = threading.Event(); stopped.set()
    run(stopped, load_credentials_fn=lambda: None,
        start_business_app_fn=lambda **kwargs: (seen.update(kwargs), SimpleNamespace(close=lambda: None, engine="e"))[1],
        production_handoff=ProductionJobHandoff(old_owner_stopped=True, jobs_to_start=frozenset({"inventory_daily"}),
                                                purchase_intake_approved=True),
        production_services=BusinessJobServices(lambda: None, lambda: None, lambda: None, lambda *a, **k: None),
        business_purchase_intake_factory=factory)
    assert seen["business_purchase_intake_factory"] is factory


@pytest.mark.parametrize("approved", [True, False])
def test_standalone_handoff_injects_intake_only_when_approved(monkeypatch, tmp_path, approved):
    from mobile_app import runner, standalone_handoff

    path = tmp_path / "handoff.json"
    path.write_text(json.dumps({
        "old_owner_stopped": True, "jobs_to_start": ["inventory_daily"], "order_poll_policy_reviewed": False,
        "previous_order_poll_at": None, "live_repricing_approved": False, "purchase_intake_approved": approved, "app_workflows_approved": False,
        "reviewed_by": "owner", "reviewed_at": "2026-11-16"}), encoding="utf-8")
    monkeypatch.setenv("INVENTORYIQ_HANDOFF_FILE", str(path))
    monkeypatch.setattr("signal.signal", lambda *_: None)
    seen = {}
    monkeypatch.setattr(runner, "run", lambda stop, **kwargs: seen.update(kwargs))
    standalone_handoff.main()
    assert seen["production_handoff"].purchase_intake_approved is approved
    expected = standalone_handoff.business_purchase_intake_factory if approved else None
    assert seen["business_purchase_intake_factory"] is expected


def test_standalone_factory_binds_the_add_sheet_path():
    from mobile_app.business_purchase_intake import existing_sheet_tabs
    from mobile_app.standalone_handoff import business_purchase_intake_factory
    from services.inventory_service import sync_inventory_unit_to_sheet
    from services.sheets import get_inventory_sheet

    engine = SimpleNamespace()
    intake = business_purchase_intake_factory(engine)
    assert intake.engine is engine and intake.scope == "business"
    assert intake.sheet_factory is get_inventory_sheet and intake.tab_reader is existing_sheet_tabs
    assert intake.sync_unit is sync_inventory_unit_to_sheet


# ----- PostgreSQL (local Docker test database only) ---------------------------

POSTGRES_URL = os.getenv("TEST_POSTGRES_DATABASE_URL", "").strip()


@pytest.mark.skipif(not POSTGRES_URL, reason="TEST_POSTGRES_DATABASE_URL is not configured")
def test_postgres_live_intake_locks_allocates_retries_and_keeps_pending_sheet(monkeypatch):
    from services.database import create_engine_for_url

    monkeypatch.setenv("DATABASE_URL", POSTGRES_URL)
    engine = create_engine_for_url(POSTGRES_URL)
    try:
        with engine.begin() as connection:
            connection.execute(text(
                "TRUNCATE phone_intake_batches, carton_shipments, app_shipments, app_sale_items, app_sales, packing_items, "
                "packing_cartons, label_scans, inventory_audit, inventory_units, inventory_id_sequence, "
                "processed_stockx_orders RESTART IDENTITY"))
        world = World(engine)
        _, (one, created) = world.review_confirm(purchase())
        assert created and one == ["INV-000001"]
        body = purchase(style_code="PG-2", quantity=3)
        _, (many, created) = world.review_confirm(body)
        assert created and many == ["INV-000002", "INV-000003", "INV-000004"]
        review = world.intake.review(normalize_purchase(body))
        assert world.intake.confirm(normalize_purchase(body), review["snapshot"]) == (many, False)
        stale = world.intake.review(normalize_purchase(purchase(style_code="PG-3")))
        world.review_confirm(purchase(style_code="PG-4"))
        with pytest.raises(IntakeConflict, match="Inventory changed"):
            world.intake.confirm(normalize_purchase(stale["purchase"]), stale["snapshot"])
        world.sheet.fail_batch_before_apply = True
        _, (pending, _) = world.review_confirm(purchase(style_code="PG-5"))
        repository = world.intake.repository
        assert repository.get(pending[0]).sheet_sync_status != "synced"
        world.sheet.fail_batch_before_apply = False
        assert retry_inventory_sheet_sync(pending[0], sheet=world.sheet, repository=repository)[0].sheet_synced
        assert world.sheet_ids() == one + many + ["INV-000005", pending[0]]
        from tests.mobile_app.test_batch_intake import batch
        mixed = normalize_batch(batch())
        review = world.intake.review(mixed)
        mixed_ids, created = world.intake.confirm(mixed, review["snapshot"])
        assert created and len(mixed_ids) == 4
        assert world.sheet_ids()[-4:] == mixed_ids
        assert [repository.get(i).size for i in mixed_ids] == ["11", "11", "10.5", "6Y"]
        assert world.intake.confirm(mixed, review["snapshot"]) == (mixed_ids, False)
    finally:
        with engine.begin() as connection:
            connection.execute(text(
                "TRUNCATE phone_intake_batches, inventory_audit, inventory_units, inventory_id_sequence "
                "RESTART IDENTITY CASCADE"))
        engine.dispose()


def test_live_intake_refuses_a_receipt_reference_before_reading_or_saving(world):
    # Owner decision 2026-11-16: receipt references are not enabled for live intake yet,
    # so live intake never needs the Sheet's Receipt Reference header.
    body = normalize_purchase(purchase(receipt_reference="R-1"))
    with pytest.raises(ValueError, match="Receipt references are not enabled yet"):
        world.intake.review(body)
    with pytest.raises(ValueError, match="Receipt references are not enabled yet"):
        world.intake.confirm(body, "snapshot:digest")
    assert world.reads == 0 and world.sheet_ids() == []
    assert world.intake.repository.list_units() == []
    blank = normalize_purchase(purchase(receipt_reference="   "))
    assert world.intake.review(blank)["mode"] == "business"


def test_business_route_returns_the_receipt_reference_refusal(world):
    _, client = business_app(world.intake)
    response = client.post("/api/intake/review", json=purchase(receipt_reference="R-1"),
                           headers=HEADERS, base_url=ORIGIN)
    assert response.status_code == 400
    assert response.get_json()["error"] == "Receipt references are not enabled yet"
    assert world.reads == 0 and world.intake.repository.list_units() == []


def test_signed_in_business_batch_scans_saves_and_recovers_by_id(world):
    from tests.mobile_app.test_batch_intake import batch

    app, client = business_app(world.intake)
    scanner = client.get("/", base_url=ORIGIN)
    assert b"Scan a batch" in scanner.data
    assert b"Review batch" in client.get("/batch", base_url=ORIGIN).data
    raw = batch()
    review_url, confirm_url = "/api/intake/batch/review", "/api/intake/batch/confirm"
    unsigned = app.test_client()
    assert unsigned.get("/batch", base_url=ORIGIN).location == "/login"
    assert unsigned.post(review_url, json=raw, headers=HEADERS, base_url=ORIGIN).status_code == 401
    review = client.post(review_url, json=raw, headers=HEADERS, base_url=ORIGIN).get_json()
    confirm = {"purchase": raw, "review_token": review["review_token"], "acknowledge_duplicates": False}
    assert client.post(confirm_url, json=confirm, headers=HEADERS, base_url=ORIGIN).status_code == 403
    assert world.sheet_ids() == [] and world.intake.repository.list_units() == []

    write = {**HEADERS, "X-CSRF-Token": review["csrf_token"]}
    world.sheet.fail_batch_after_apply = True
    response = client.post(confirm_url, json=confirm, headers=write, base_url=ORIGIN)
    assert response.status_code == 201
    ids = response.json["inventory_ids"]
    assert ids == [f"INV-{i:06d}" for i in range(1, 5)]
    assert [row["sheet_sync_status"] for row in response.json["sheet"]] == ["retry_pending"] * len(ids)
    assert world.sheet_ids() == ids and len(world.sheet.batch_updates) == 1

    rereview = client.post(review_url, json=raw, headers=HEADERS, base_url=ORIGIN).get_json()
    assert rereview["existing_ids"] == ids
    confirm["review_token"] = rereview["review_token"]
    retry = client.post(confirm_url, json=confirm, headers=write, base_url=ORIGIN)
    assert retry.status_code == 200 and retry.json["inventory_ids"] == ids
    assert [row["sheet_sync_status"] for row in retry.json["sheet"]] == ["synced"] * len(ids)
    assert world.sheet_ids() == ids and len(world.sheet.batch_updates) == 1
    assert [(unit.product_name, str(unit.total_cost)) for unit in world.intake.repository.list_units()] == [
        ("Test Bucks", "113.00"), ("Test Bucks", "113.00"), ("Test Lakers", "102.15"), ("Test Junior", "105.00")]
