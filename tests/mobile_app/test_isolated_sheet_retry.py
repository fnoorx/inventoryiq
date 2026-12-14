"""One-unit fake-Sheet retry requests never reach the business adapter."""

from decimal import Decimal
from threading import Event
import time
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, update

from mobile_app.isolated_sheet_retry import IsolatedSheetRetry
from mobile_app.preview_auth import protect_preview
from mobile_app.server import create_app
from services.database_tables import activity_events, inventory_units
from services.inventory_repository import InventoryRepository, InventoryUnitInput
from services.inventory_service import InventoryRetryResult


ID = "INV-000001"
OWNER = "test-owner"
PRIVATE = "Bearer SECRET customer@example.com https://provider.invalid/private"


@pytest.fixture
def isolated(tmp_path):
    path = tmp_path / "sheet-retry.sqlite3"
    repository = InventoryRepository(path)
    item = repository.create_unit(InventoryUnitInput(
        location="Private seller", purchase_date="11/01/2026", item_type="Footwear",
        product_name="Synthetic test shoe", style_code="TEST-001", size="9W",
        price_paid=Decimal("99.99"), total_cost=Decimal("112.99")))
    assert item[0].inventory_id == ID
    with repository.engine.begin() as connection:
        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ID).values(
            sheet_sync_status="retry_pending", sheet_pending_fields="status"))
    repository.engine.dispose()
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        yield engine, path
    finally:
        engine.dispose()


def make_controller(isolated, callback):
    engine, path = isolated
    return IsolatedSheetRetry(engine=engine, scope="isolated_test",
                              test_database_path=path, retry_fn=callback)


def wait_for(controller, request_id, owner=OWNER):
    for _ in range(200):
        result = controller.status(owner=owner, request_id=request_id)
        if result["status"] != "running":
            return result
        time.sleep(0.005)
    raise AssertionError("Synthetic retry did not finish")


def test_review_confirm_and_lost_reply_are_idempotent_with_fake_sheet(isolated):
    engine, _ = isolated
    fake_sheet = {ID: "pending"}
    calls = []

    def fake_retry(inventory_id):
        calls.append(inventory_id)
        assert inventory_id == ID and fake_sheet[ID] == "pending"
        fake_sheet[ID] = "synced"
        with engine.begin() as connection:
            connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ID).values(
                sheet_sync_status="synced", sheet_pending_fields=None))
        return [InventoryRetryResult(inventory_id=ID, sheet_synced=True, sheet_row=7)]

    controller = make_controller(isolated, fake_retry)
    request_id = uuid4().hex
    try:
        review = controller.review(owner=OWNER, inventory_id=ID)
        assert review["sheet_sync_status"] == "retry_pending"
        assert review["sheet_pending_fields"] == "status"
        first = controller.confirm(owner=OWNER, inventory_id=ID, request_id=request_id,
                                   review_token=review["review_token"])
        assert first["status"] in {"running", "succeeded"}
        assert wait_for(controller, request_id)["status"] == "succeeded"
        assert controller.confirm(owner=OWNER, inventory_id=ID, request_id=request_id,
                                  review_token=review["review_token"])["status"] == "succeeded"
        assert calls == [ID] and fake_sheet == {ID: "synced"}
    finally:
        controller.close()
    recovered = make_controller(isolated, lambda _id: pytest.fail("A saved request must not replay"))
    try:
        assert recovered.status(owner=OWNER, request_id=request_id)["status"] == "succeeded"
        assert recovered.status(owner="other-owner", request_id=request_id) is None
        with engine.connect() as connection:
            events = connection.execute(select(activity_events)).mappings().all()
        assert len(events) == 2 and ID in repr(events)
    finally:
        recovered.close()


def test_stale_review_identity_hold_and_wrong_request_do_not_call_sheet(isolated):
    engine, _ = isolated
    calls = []
    controller = make_controller(isolated, lambda _id: calls.append(1))
    try:
        review = controller.review(owner=OWNER, inventory_id=ID)
        with engine.begin() as connection:
            connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ID).values(
                total_cost=Decimal("120.00")))
        with pytest.raises(ValueError, match="changed"):
            controller.confirm(owner=OWNER, inventory_id=ID, request_id=uuid4().hex,
                               review_token=review["review_token"])
        with engine.begin() as connection:
            connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ID).values(
                identity_hold="review duplicate identity"))
        with pytest.raises(ValueError, match="not eligible"):
            controller.review(owner=OWNER, inventory_id=ID)
        with pytest.raises(ValueError, match="permanent inventory ID"):
            controller.review(owner=OWNER, inventory_id="INV-0")
        assert calls == []
    finally:
        controller.close()


def test_second_request_for_same_id_cannot_queue_while_first_is_running(isolated):
    entered, release = Event(), Event()
    calls = []
    def fake(inventory_id):
        calls.append(inventory_id)
        entered.set()
        assert release.wait(2)
        return [InventoryRetryResult(inventory_id=ID, sheet_synced=False)]
    controller = make_controller(isolated, fake)
    first_id, second_id = uuid4().hex, uuid4().hex
    try:
        review = controller.review(owner=OWNER, inventory_id=ID)
        controller.confirm(owner=OWNER, inventory_id=ID, request_id=first_id,
                           review_token=review["review_token"])
        assert entered.wait(2)
        with pytest.raises(ValueError, match="already running"):
            controller.confirm(owner=OWNER, inventory_id=ID, request_id=second_id,
                               review_token=review["review_token"])
        assert controller.status(owner=OWNER, request_id=second_id) is None
        release.set()
        assert wait_for(controller, first_id)["status"] == "needs_review"
        assert calls == [ID]
    finally:
        release.set()
        controller.close()


def test_callback_uncertainty_is_generic_and_interrupted_request_never_replays(isolated):
    engine, _ = isolated
    def failing(_inventory_id):
        raise RuntimeError(PRIVATE)
    controller = make_controller(isolated, failing)
    request_id = uuid4().hex
    try:
        review = controller.review(owner=OWNER, inventory_id=ID)
        controller.confirm(owner=OWNER, inventory_id=ID, request_id=request_id,
                           review_token=review["review_token"])
        assert wait_for(controller, request_id)["status"] == "needs_review"
        with engine.connect() as connection:
            assert PRIVATE not in repr(connection.execute(select(activity_events)).all())
    finally:
        controller.close()
    interrupted = uuid4().hex
    with engine.begin() as connection:
        connection.execute(activity_events.insert().values(
            event_key=f"sheet-retry:{interrupted}:started", kind="manual.sheet_retry",
            status="started", severity="info", title="Test Sheet retry started",
            summary=f"Sheet retry requested for test unit {ID}.",
            detail=f"Owner: {OWNER}\nInventory ID: {ID}", action_url=f"/stock/{ID}",
            occurred_at="2026-11-15T00:00:00+00:00"))
    restarted = make_controller(isolated, lambda _id: pytest.fail("Interrupted retry must not replay"))
    try:
        assert restarted.status(owner=OWNER, request_id=interrupted)["status"] == "needs_review"
        assert restarted.confirm(owner=OWNER, inventory_id=ID, request_id=interrupted,
                                 review_token="invalid")["status"] == "needs_review"
    finally:
        restarted.close()


def test_route_requires_preview_session_https_origin_csrf_and_business_rejects(isolated):
    engine, _ = isolated
    calls = []
    def fake(inventory_id):
        calls.append(inventory_id)
        with engine.begin() as connection:
            connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == ID).values(
                sheet_sync_status="synced"))
        return [InventoryRetryResult(inventory_id=ID, sheet_synced=True)]
    controller = make_controller(isolated, fake)
    origin = "https://localhost"
    headers = {"Origin": origin, "X-Scan-Request": "1"}
    app = create_app(sheet_retry=controller)
    protect_preview(app, "123456")
    unsigned = app.test_client()
    assert unsigned.get("/api/operations/sheet-retry/config", base_url=origin,
                        headers=headers).status_code == 401
    client = app.test_client()
    with client.session_transaction(base_url=origin) as state:
        state["authenticated_at"] = time.time()
    try:
        config = client.get("/api/operations/sheet-retry/config", base_url=origin,
                            headers=headers).get_json()
        assert config["enabled"] is True and config["scope"] == "isolated_test"
        token = config["csrf_token"]
        body = {"scope": "isolated_test", "inventory_id": ID}
        route = "/api/operations/sheet-retry/review"
        assert client.post(route, base_url=origin, headers=headers, json=body).status_code == 403
        assert client.post(route, base_url=origin, headers={**headers, "Origin": "https://evil.test",
               "X-CSRF-Token": token}, json=body).status_code == 403
        reviewed = client.post(route, base_url=origin, headers={**headers, "X-CSRF-Token": token},
                               json=body).get_json()
        assert reviewed["inventory_id"] == ID
        request_id = uuid4().hex
        confirm = client.post("/api/operations/sheet-retry/confirm", base_url=origin,
            headers={**headers, "X-CSRF-Token": token}, json={**body, "request_id": request_id,
            "review_token": reviewed["review_token"]})
        assert confirm.status_code == 202
        assert wait_for(controller, request_id, owner="preview-owner")["status"] == "succeeded"
        assert calls == [ID]
        with pytest.raises(ValueError, match="isolated test"):
            create_app(inventory_mode="business_readonly", sheet_retry=controller)
    finally:
        controller.close()


def test_live_path_and_mismatched_storage_are_refused(isolated, tmp_path):
    engine, path = isolated
    with pytest.raises(ValueError, match="isolated"):
        IsolatedSheetRetry(engine=engine, scope="production", test_database_path=path,
                           retry_fn=lambda _id: None)
    with pytest.raises(ValueError, match="separate SQLite"):
        IsolatedSheetRetry(engine=engine, scope="isolated_test",
                           test_database_path=tmp_path / "other.sqlite3", retry_fn=lambda _id: None)
