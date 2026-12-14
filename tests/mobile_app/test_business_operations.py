"""Business operations through signed-in HTTPS routes, with fakes only.

Each operation calls the existing service (real reconcile/linking services on a
synthetic SQLite repository and fake Sheet/StockX reader; spies for the jobs
that need live StockX/Sheet clients). No network, Sheet, StockX or AWS access.
"""

import json
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from mobile_app.business_auth import protect_business
from mobile_app.business_operations import BusinessOperations, OperationServices, _owner_key
from mobile_app.job_adapters import DAILY_STEPS
from mobile_app.server import create_app
from services.daily_sync import DailySyncResult
from services.database_tables import activity_events
from services.inventory_jobs import exclusive
from services.inventory_reconcile import compute_reconcile, reconcile_sheet_to_db
from services.inventory_repository import FieldChange, InventoryRepository
from services.inventory_service import InventoryRetryResult
from services.stockx_listing_link import link_listing_manually, link_stockx_listings
from services.stockx_order_sheet_sync import StockxOrderSyncResult
from tests.services.test_inventory_reconcile import HEADERS as RECONCILE_HEADERS, ReadOnlySheet, sheet_row
from tests.services.test_stockx_history_link import FakeSheet
from tests.services.test_stockx_listing_link import FakeReader, LISTING_COLUMN, add, listing, sheet_rows


ORIGIN = "https://inventory.example.test"
HEADERS = {"Origin": ORIGIN, "X-Scan-Request": "1"}


def request_id():
    return uuid4().hex


def daily_result():
    return DailySyncResult(
        sheet_retry=SimpleNamespace(written=[]), backfill=SimpleNamespace(assigned=[], imported_existing=[]),
        reconcile_preview=SimpleNamespace(changes=[], blocked=[], unblocked=[]),
        links=SimpleNamespace(linked=[{"inventory_id": "INV-000001"}], unlinked_stale=[]),
        completed=list(DAILY_STEPS))


def order_result():
    return StockxOrderSyncResult(updated=[SimpleNamespace(inventory_id="INV-000002", sheet_written=True)],
                                 sheet_retry=SimpleNamespace(written=[]))


class Env:
    """One controller, app and client with spied service callables."""

    def __init__(self, tmp_path, *, sheet=None, reader=None, **overrides):
        self.repository = InventoryRepository(tmp_path / "business-ops.sqlite3")
        self.sheet, self.reader = sheet, reader
        self.calls = []
        self.order = []

        def retry_sheet(inventory_id, *, sheet, repository):
            repository.mark_sheet_synced(inventory_id, 2)
            return [InventoryRetryResult(inventory_id=inventory_id, sheet_synced=True, sheet_row=2)]

        defaults = dict(
            ensure_valid_token=lambda: self.order.append("token"),
            daily_sync=lambda: (self.order.append("daily"), daily_result())[1],
            order_sync=lambda: (self.order.append("orders"), order_result())[1],
            retry_sheet=retry_sheet, reconcile=reconcile_sheet_to_db, compute_reconcile=compute_reconcile,
            link_listings=link_stockx_listings, link_manually=link_listing_manually,
        )
        defaults.update(overrides)

        def spy(name, function):
            def wrapper(*args, **kwargs):
                self.calls.append((name, args, kwargs))
                return function(*args, **kwargs)
            return wrapper

        services = OperationServices(
            **{name: spy(name, function) for name, function in defaults.items()},
            repository_factory=lambda: self.repository, sheet_factory=lambda: self.sheet,
            reader_factory=lambda budget: (self.calls.append(("reader", (budget,), {})), self.reader)[1],
            listing_budget=200)
        self.ops = BusinessOperations(engine=self.repository.engine, services=services)
        self.app = create_app(inventory_mode="business_readonly", business_operations=self.ops,
                              activity_browser=None)
        protect_business(self.app, origin=ORIGIN,
                         issuer="https://cognito-idp.ca-central-1.amazonaws.com/ca-central-1_Test123",
                         client_id="testclient123", allowed_emails=["owner@example.test"],
                         session_key="synthetic-key-" * 8)
        self.client = self.app.test_client()
        with self.client.session_transaction(base_url=ORIGIN) as state:
            state["business_user"] = "owner-sub"
            state["business_until"] = int(time.time()) + 3600
        self.csrf = self.get("/api/operations/manual/config").get_json()["csrf_token"]

    def named(self, name):
        return [call for call in self.calls if call[0] == name]

    def get(self, path):
        return self.client.get(path, base_url=ORIGIN, headers=HEADERS)

    def post(self, path, body, headers=None):
        return self.client.post(path, base_url=ORIGIN, json={"scope": "business", **body},
                                headers=headers or {**HEADERS, "X-CSRF-Token": self.csrf})

    def drain(self):
        self.ops._pool.submit(lambda: None).result(timeout=10)

    def events(self):
        with self.repository.engine.connect() as connection:
            return {row.event_key: row for row in connection.execute(select(activity_events))}

    def result_event(self, rid):
        return self.events().get(f"ops:{rid}:result")


@pytest.fixture
def env(tmp_path):
    environment = Env(tmp_path)
    yield environment
    environment.ops.close()


@pytest.fixture
def held_lock():
    """Simulate the scheduled job owner running an inventory job."""
    started, release = threading.Event(), threading.Event()

    def hold():
        with exclusive("the daily sync"):
            started.set()
            release.wait(10)

    thread = threading.Thread(target=hold)
    thread.start()
    started.wait(5)
    yield
    release.set()
    thread.join(5)


# ----- injection and access ------------------------------------------------

def test_nothing_is_registered_without_injection():
    app = create_app(inventory_mode="business_readonly")
    protect_business(app, origin=ORIGIN,
                     issuer="https://cognito-idp.ca-central-1.amazonaws.com/ca-central-1_Test123",
                     client_id="testclient123", allowed_emails=["owner@example.test"],
                     session_key="synthetic-key-" * 8)
    client = app.test_client()
    with client.session_transaction(base_url=ORIGIN) as state:
        state["business_user"], state["business_until"] = "owner-sub", int(time.time()) + 3600
    # Only the isolated preview-session routes exist; they never enable here.
    for path in ("/api/operations/manual/config", "/api/operations/sheet-retry/config",
                 "/api/operations/listing-links/config", "/api/operations/reconcile-apply/config"):
        body = client.get(path, base_url=ORIGIN, headers=HEADERS).get_json()
        assert body.get("enabled") is not True and "csrf_token" not in body
    assert client.post("/api/operations/listing-links/auto/review", base_url=ORIGIN,
                       headers=HEADERS, json={}).status_code in {404, 405}


def test_business_controller_is_refused_outside_business_mode(tmp_path):
    environment = Env(tmp_path)
    try:
        with pytest.raises(ValueError, match="business sign-in mode"):
            create_app(business_operations=environment.ops)
    finally:
        environment.ops.close()


WRITES = [
    ("/api/operations/manual/inventory_daily", {"request_id": "0" * 32}),
    ("/api/operations/sheet-retry/review", {"inventory_id": "INV-000001"}),
    ("/api/operations/sheet-retry/confirm", {"inventory_id": "INV-000001", "request_id": "0" * 32,
                                             "review_token": "x"}),
    ("/api/operations/reconcile-apply/review", {}),
    ("/api/operations/reconcile-apply/confirm", {"request_id": "0" * 32, "review_token": "x"}),
    ("/api/operations/listing-links/review", {"inventory_id": "INV-000001", "listing_id": "L-1"}),
    ("/api/operations/listing-links/confirm", {"inventory_id": "INV-000001", "listing_id": "L-1",
                                               "request_id": "0" * 32, "review_token": "x"}),
    ("/api/operations/listing-links/auto/review", {}),
    ("/api/operations/listing-links/auto/confirm", {"request_id": "0" * 32, "review_token": "x"}),
]


@pytest.mark.parametrize("path,body", WRITES)
def test_writes_require_signed_in_same_origin_app_request_with_csrf(env, path, body):
    unauthenticated = env.app.test_client()
    assert unauthenticated.post(path, base_url=ORIGIN, json={"scope": "business", **body},
                                headers={**HEADERS, "X-CSRF-Token": env.csrf}).status_code == 401
    assert env.post(path, body, headers={**HEADERS, "Origin": "https://evil.example",
                                         "X-CSRF-Token": env.csrf}).status_code == 403
    assert env.post(path, body, headers={"Origin": ORIGIN, "X-CSRF-Token": env.csrf}).status_code == 403
    assert env.post(path, body, headers=HEADERS).status_code == 403
    assert env.post(path, body, headers={**HEADERS, "X-CSRF-Token": "wrong"}).status_code == 403
    assert env.calls == []


def test_config_reports_business_scope(env):
    manual = env.get("/api/operations/manual/config").get_json()
    assert manual["enabled"] is True and manual["scope"] == "business"
    assert manual["actions"] == ["inventory_daily", "stockx_orders"]
    assert env.get("/api/operations/listing-links/config").get_json()["automatic"] is True


# ----- manual inventory and order sync -------------------------------------

@pytest.mark.parametrize("action,service,expected", [
    ("inventory_daily", "daily_sync", "INV-000001"), ("stockx_orders", "order_sync", "INV-000002")])
def test_manual_sync_calls_the_service_once_after_a_token_check(env, action, service, expected):
    rid = request_id()
    reply = env.post(f"/api/operations/manual/{action}", {"request_id": rid})
    assert reply.status_code == 202 and reply.get_json()["status"] in {"running", "succeeded"}
    env.drain()
    assert env.named(service) == [(service, (), {})]
    assert env.order == ["token", "daily" if action == "inventory_daily" else "orders"]
    status = env.get(f"/api/operations/manual/{rid}").get_json()
    assert status["status"] == "succeeded" and status["request_id"] == rid
    event = env.result_event(rid)
    assert event.kind == f"manual.{action}" and expected in event.detail

    repeat = env.post(f"/api/operations/manual/{action}", {"request_id": rid})
    assert repeat.get_json()["status"] == "succeeded"
    env.drain()
    assert len(env.named(service)) == 1


def test_manual_request_id_cannot_be_reused_for_another_job(env):
    rid = request_id()
    env.post("/api/operations/manual/inventory_daily", {"request_id": rid})
    env.drain()
    reply = env.post("/api/operations/manual/stockx_orders", {"request_id": rid})
    assert reply.status_code == 409 and env.named("order_sync") == []


def test_manual_sync_exception_after_start_needs_review_and_is_not_retried(tmp_path):
    def boom():
        raise RuntimeError("provider said secret-token-123")
    environment = Env(tmp_path, daily_sync=boom)
    try:
        rid = request_id()
        environment.post("/api/operations/manual/inventory_daily", {"request_id": rid})
        environment.drain()
        event = environment.result_event(rid)
        assert event.status == "needs_review" and "uncertain" in event.summary
        assert "secret" not in (event.detail or "") + event.summary
        environment.post("/api/operations/manual/inventory_daily", {"request_id": rid})
        environment.drain()
        assert len(environment.named("daily_sync")) == 1
    finally:
        environment.ops.close()


def test_manual_sync_token_failure_runs_nothing(tmp_path):
    def no_token():
        raise RuntimeError("refresh failed")
    environment = Env(tmp_path, ensure_valid_token=no_token)
    try:
        rid = request_id()
        environment.post("/api/operations/manual/stockx_orders", {"request_id": rid})
        environment.drain()
        assert environment.result_event(rid).status == "failed"
        assert environment.named("order_sync") == []
    finally:
        environment.ops.close()


def test_manual_sync_reports_busy_while_the_job_owner_runs(env, held_lock):
    rid = request_id()
    reply = env.post("/api/operations/manual/inventory_daily", {"request_id": rid})
    assert reply.status_code == 409 and "daily sync" in reply.get_json()["error"]
    assert env.calls == [] and env.get(f"/api/operations/manual/{rid}").status_code == 404


def test_lost_claim_without_result_reads_needs_review(env):
    rid = request_id()
    binding = env.ops._binding(_owner_key("owner-sub"), "inventory_daily", ())
    assert env.ops._claim(rid, "inventory_daily", binding, "Inventory sync requested from the app.", "/activity")
    env.ops._active.discard(rid)  # A restart: the claim exists, no result was saved.
    assert env.get(f"/api/operations/manual/{rid}").get_json()["status"] == "needs_review"
    assert env.post("/api/operations/manual/inventory_daily", {"request_id": rid}).get_json()["status"] == "needs_review"
    env.drain()
    assert env.named("daily_sync") == []


# ----- ID-scoped Sheet retry -----------------------------------------------

def pending_unit(env):
    return add(env.repository, "Inventory")


def test_sheet_retry_review_then_confirm_calls_the_service_for_that_id(env):
    unit = pending_unit(env)
    review = env.post("/api/operations/sheet-retry/review", {"inventory_id": unit}).get_json()
    assert review["scope"] == "business" and review["sheet_sync_status"] == "pending"
    rid = request_id()
    reply = env.post("/api/operations/sheet-retry/confirm", {"inventory_id": unit, "request_id": rid,
                                                             "review_token": review["review_token"]})
    assert reply.status_code == 202 and reply.get_json()["status"] == "succeeded"
    [(_, args, kwargs)] = env.named("retry_sheet")
    assert args == (unit,) and kwargs["repository"] is env.repository and kwargs["sheet"] is env.sheet
    assert unit in env.result_event(rid).summary
    again = env.post("/api/operations/sheet-retry/confirm", {"inventory_id": unit, "request_id": rid,
                                                             "review_token": review["review_token"]})
    assert again.get_json()["status"] == "succeeded" and len(env.named("retry_sheet")) == 1
    assert env.get(f"/api/operations/sheet-retry/{rid}").get_json()["inventory_id"] == unit


def test_sheet_retry_refuses_a_stale_review(env):
    unit = pending_unit(env)
    review = env.post("/api/operations/sheet-retry/review", {"inventory_id": unit}).get_json()
    current = env.repository.get(unit)
    env.repository.apply_field_changes(
        {unit: [FieldChange("product_name", current.product_name, "Changed name")]}, source="test")
    reply = env.post("/api/operations/sheet-retry/confirm", {"inventory_id": unit, "request_id": request_id(),
                                                             "review_token": review["review_token"]})
    assert reply.status_code == 409 and env.named("retry_sheet") == []


def test_sheet_retry_exception_after_start_needs_review(tmp_path):
    def boom(*args, **kwargs):
        raise RuntimeError("lost reply")
    environment = Env(tmp_path, retry_sheet=boom)
    try:
        unit = pending_unit(environment)
        review = environment.post("/api/operations/sheet-retry/review", {"inventory_id": unit}).get_json()
        rid = request_id()
        reply = environment.post("/api/operations/sheet-retry/confirm", {
            "inventory_id": unit, "request_id": rid, "review_token": review["review_token"]})
        assert reply.get_json()["status"] == "needs_review"
        assert "uncertain" in environment.result_event(rid).summary
    finally:
        environment.ops.close()


def test_sheet_retry_is_busy_while_another_inventory_job_runs(env, held_lock):
    unit = pending_unit(env)
    review = env.post("/api/operations/sheet-retry/review", {"inventory_id": unit}).get_json()
    rid = request_id()
    reply = env.post("/api/operations/sheet-retry/confirm", {"inventory_id": unit, "request_id": rid,
                                                             "review_token": review["review_token"]})
    assert reply.status_code == 409 and env.named("retry_sheet") == []
    assert env.get(f"/api/operations/sheet-retry/{rid}").status_code == 404


# ----- reconcile preview and reviewed apply --------------------------------

def reconcile_env(tmp_path, **overrides):
    from tests.services.test_inventory_reconcile import add_unit
    environment = Env(tmp_path, **overrides)
    add_unit(environment.repository, "INV-000001")
    environment.sheet = ReadOnlySheet([RECONCILE_HEADERS, sheet_row("INV-000001", product_name="BRAND NEW NAME")])
    return environment


def test_reconcile_review_and_confirm_apply_exactly_the_reviewed_plan(tmp_path):
    environment = reconcile_env(tmp_path)
    try:
        review = environment.post("/api/operations/reconcile-apply/review", {}).get_json()
        assert review["eligible"] is True and review["changes"] == [
            {"inventory_id": "INV-000001", "field": "product_name", "old_value": "BRAND TEST SHOE",
             "new_value": "BRAND NEW NAME"}]
        assert environment.repository.get("INV-000001").product_name == "BRAND TEST SHOE"
        rid = request_id()
        reply = environment.post("/api/operations/reconcile-apply/confirm",
                                 {"request_id": rid, "review_token": review["review_token"]}).get_json()
        assert reply["status"] == "succeeded" and reply["second_preview_noop"] is True
        assert environment.repository.get("INV-000001").product_name == "BRAND NEW NAME"
        applies = [call for call in environment.named("reconcile") if call[2]["apply"] is True]
        assert len(applies) == 1 and applies[0][2]["repository"] is environment.repository
        assert "INV-000001" in environment.result_event(rid).detail
        repeat = environment.post("/api/operations/reconcile-apply/confirm",
                                  {"request_id": rid, "review_token": review["review_token"]}).get_json()
        assert repeat["status"] == "succeeded"
        assert len([c for c in environment.named("reconcile") if c[2]["apply"] is True]) == 1
        assert environment.get(f"/api/operations/reconcile-apply/{rid}").get_json()["status"] == "succeeded"
    finally:
        environment.ops.close()


def test_reconcile_refuses_when_the_sheet_changed_after_review(tmp_path):
    environment = reconcile_env(tmp_path)
    try:
        review = environment.post("/api/operations/reconcile-apply/review", {}).get_json()
        environment.sheet.rows[1] = sheet_row("INV-000001", product_name="SOMETHING ELSE")
        reply = environment.post("/api/operations/reconcile-apply/confirm",
                                 {"request_id": request_id(), "review_token": review["review_token"]})
        assert reply.status_code == 409
        assert [c for c in environment.named("reconcile") if c[2]["apply"] is True] == []
        assert environment.repository.get("INV-000001").product_name == "BRAND TEST SHOE"
    finally:
        environment.ops.close()


def test_reconcile_exception_after_start_needs_review(tmp_path):
    def flaky(*, apply, sheet, repository):
        if apply:
            raise RuntimeError("database went away")
        return reconcile_sheet_to_db(apply=False, sheet=sheet, repository=repository)
    environment = reconcile_env(tmp_path, reconcile=flaky)
    try:
        review = environment.post("/api/operations/reconcile-apply/review", {}).get_json()
        rid = request_id()
        reply = environment.post("/api/operations/reconcile-apply/confirm",
                                 {"request_id": rid, "review_token": review["review_token"]}).get_json()
        assert reply["status"] == "needs_review"
        assert environment.result_event(rid).status == "needs_review"
    finally:
        environment.ops.close()


def test_reconcile_review_is_busy_while_the_job_owner_runs(tmp_path, held_lock):
    environment = reconcile_env(tmp_path)
    try:
        reply = environment.post("/api/operations/reconcile-apply/review", {})
        assert reply.status_code == 409 and environment.named("reconcile") == []
    finally:
        environment.ops.close()


# ----- automatic listing links -----------------------------------------------

def links_env(tmp_path, **overrides):
    environment = Env(tmp_path, **overrides)
    unit = add(environment.repository, "Consigned")
    environment.sheet = FakeSheet(sheet_rows(environment.repository))
    environment.reader = FakeReader(active=[listing("L-1")])
    return environment, unit


def test_auto_links_preview_then_apply_with_the_reviewed_reads(tmp_path):
    environment, unit = links_env(tmp_path)
    try:
        review = environment.post("/api/operations/listing-links/auto/review", {}).get_json()
        assert review["linked"] == [{"inventory_id": unit, "listing_id": "L-1", "new_status": None}]
        assert environment.repository.get(unit).stockx_listing_id is None
        reads_after_review = environment.reader.requests_made
        rid = request_id()
        reply = environment.post("/api/operations/listing-links/auto/confirm",
                                 {"request_id": rid, "review_token": review["review_token"]}).get_json()
        assert reply["status"] == "succeeded"
        assert environment.repository.get(unit).stockx_listing_id == "L-1"
        assert environment.sheet.rows[1][LISTING_COLUMN] == "L-1"
        applies = [c for c in environment.named("link_listings") if c[2]["apply"] is True]
        assert len(applies) == 1
        # One fresh confirmation preview; apply replayed it instead of reading again.
        assert environment.reader.requests_made == 2 * reads_after_review
        assert environment.order.count("token") == 2
        assert unit in environment.result_event(rid).detail
        environment.post("/api/operations/listing-links/auto/confirm",
                         {"request_id": rid, "review_token": review["review_token"]})
        assert len([c for c in environment.named("link_listings") if c[2]["apply"] is True]) == 1
        status = environment.get(f"/api/operations/listing-links/requests/{rid}").get_json()
        assert status["status"] == "succeeded" and status["operation"] == "listing_links"
    finally:
        environment.ops.close()


def test_auto_links_refuse_when_listings_changed_after_review(tmp_path):
    environment, unit = links_env(tmp_path)
    try:
        review = environment.post("/api/operations/listing-links/auto/review", {}).get_json()
        environment.reader.active.append(listing("L-2", inventory_type="STANDARD", size="9"))
        reply = environment.post("/api/operations/listing-links/auto/confirm",
                                 {"request_id": request_id(), "review_token": review["review_token"]})
        assert reply.status_code == 409
        assert [c for c in environment.named("link_listings") if c[2]["apply"] is True] == []
        assert environment.repository.get(unit).stockx_listing_id is None
    finally:
        environment.ops.close()


def test_auto_links_exception_after_start_needs_review(tmp_path):
    def flaky(*, apply, **kwargs):
        if apply:
            raise RuntimeError("Sheet timeout")
        return link_stockx_listings(apply=False, **kwargs)
    environment, _ = links_env(tmp_path, link_listings=flaky)
    try:
        review = environment.post("/api/operations/listing-links/auto/review", {}).get_json()
        rid = request_id()
        reply = environment.post("/api/operations/listing-links/auto/confirm",
                                 {"request_id": rid, "review_token": review["review_token"]}).get_json()
        assert reply["status"] == "needs_review"
        assert "uncertain" in environment.result_event(rid).summary
    finally:
        environment.ops.close()


def test_auto_links_busy_while_the_job_owner_runs(tmp_path, held_lock):
    environment, _ = links_env(tmp_path)
    try:
        assert environment.post("/api/operations/listing-links/auto/review", {}).status_code == 409
        assert environment.named("link_listings") == []
    finally:
        environment.ops.close()


# ----- manual listing link ---------------------------------------------------

def manual_env(tmp_path, **overrides):
    environment = Env(tmp_path, **overrides)
    unit = add(environment.repository, "Consigned")
    environment.sheet = FakeSheet(sheet_rows(environment.repository))
    environment.reader = FakeReader(single={"L-1": listing("L-1")})
    return environment, unit


def test_manual_link_review_then_confirm(tmp_path):
    environment, unit = manual_env(tmp_path)
    try:
        review = environment.post("/api/operations/listing-links/review",
                                  {"inventory_id": unit, "listing_id": "L-1"}).get_json()
        assert review["changes"] == [{"inventory_id": unit, "field": "stockx_listing_id",
                                      "old_value": None, "new_value": "L-1"}]
        rid = request_id()
        reply = environment.post("/api/operations/listing-links/confirm", {
            "inventory_id": unit, "listing_id": "L-1", "request_id": rid,
            "review_token": review["review_token"]}).get_json()
        assert reply["status"] == "succeeded" and reply["inventory_id"] == unit
        assert environment.repository.get(unit).stockx_listing_id == "L-1"
        applies = [c for c in environment.named("link_manually") if c[2]["apply"] is True]
        assert len(applies) == 1 and applies[0][1] == ("L-1", unit)
        environment.post("/api/operations/listing-links/confirm", {
            "inventory_id": unit, "listing_id": "L-1", "request_id": rid,
            "review_token": review["review_token"]})
        assert len([c for c in environment.named("link_manually") if c[2]["apply"] is True]) == 1
        status = environment.get(f"/api/operations/listing-links/requests/{rid}").get_json()
        assert (status["inventory_id"], status["listing_id"]) == (unit, "L-1")
    finally:
        environment.ops.close()


def test_manual_link_refuses_when_the_listing_changed(tmp_path):
    environment, unit = manual_env(tmp_path)
    try:
        review = environment.post("/api/operations/listing-links/review",
                                  {"inventory_id": unit, "listing_id": "L-1"}).get_json()
        environment.reader.single["L-1"] = listing("L-1", amount="140")
        reply = environment.post("/api/operations/listing-links/confirm", {
            "inventory_id": unit, "listing_id": "L-1", "request_id": request_id(),
            "review_token": review["review_token"]})
        assert reply.status_code == 409 and environment.repository.get(unit).stockx_listing_id is None
    finally:
        environment.ops.close()


def test_manual_link_hides_provider_read_errors(tmp_path):
    environment, unit = manual_env(tmp_path)
    try:
        reply = environment.post("/api/operations/listing-links/review",
                                 {"inventory_id": unit, "listing_id": "L-404"})
        assert reply.status_code == 409 and "GET /selling" not in reply.get_json()["error"]
    finally:
        environment.ops.close()


def test_manual_link_exception_after_start_needs_review(tmp_path):
    def flaky(listing_id, inventory_id, *, apply, **kwargs):
        if apply:
            raise RuntimeError("lost reply")
        return link_listing_manually(listing_id, inventory_id, apply=False, **kwargs)
    environment, unit = manual_env(tmp_path, link_manually=flaky)
    try:
        review = environment.post("/api/operations/listing-links/review",
                                  {"inventory_id": unit, "listing_id": "L-1"}).get_json()
        reply = environment.post("/api/operations/listing-links/confirm", {
            "inventory_id": unit, "listing_id": "L-1", "request_id": request_id(),
            "review_token": review["review_token"]}).get_json()
        assert reply["status"] == "needs_review"
    finally:
        environment.ops.close()


def test_manual_link_busy_while_the_job_owner_runs(tmp_path, held_lock):
    environment, unit = manual_env(tmp_path)
    try:
        reply = environment.post("/api/operations/listing-links/review",
                                 {"inventory_id": unit, "listing_id": "L-1"})
        assert reply.status_code == 409 and environment.named("link_manually") == []
    finally:
        environment.ops.close()


# ----- composition -----------------------------------------------------------

def test_business_factory_injects_operations_only_when_supplied(monkeypatch):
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

    default = start_business_app()
    default.close()
    assert captured[0]["business_operations"] is None

    fake = OperationServices(*(lambda *a, **k: None for _ in range(11)))
    built = []
    runtime = start_business_app(business_operations_factory=lambda e: (
        built.append(BusinessOperations(engine=e, services=fake)), built[-1])[1])
    try:
        assert captured[1]["business_operations"] is built[0] and built[0].engine is engine
    finally:
        runtime.close()
    with pytest.raises(ValueError, match="shared PostgreSQL engine"):
        start_business_app(business_operations_factory=lambda e: BusinessOperations(
            engine=SimpleNamespace(), services=fake))


def test_runner_passes_the_factory_only_with_a_reviewed_handoff(monkeypatch):
    from mobile_app.production_business_runtime import ProductionJobHandoff
    from mobile_app.production_job_callbacks import BusinessJobServices
    from mobile_app.runner import run
    from tests.mobile_app.test_runner import settings

    settings(monkeypatch)
    factory = object.__new__(type("F", (), {"__call__": lambda self, engine: None}))
    with pytest.raises(ValueError, match="reviewed production handoff"):
        run(threading.Event(), load_credentials_fn=lambda: None, start_business_app_fn=lambda **_: None,
            business_operations_factory=factory)

    monkeypatch.setenv("INVENTORYIQ_JOBS_ENABLED", "1")
    monkeypatch.setenv("INVENTORYIQ_JOBS_SCOPE", "production_prepared")
    seen = {}
    web = SimpleNamespace(close=lambda: None, engine="engine")
    jobs = SimpleNamespace(start=lambda: None, close=lambda: None)
    monkeypatch.setattr("mobile_app.production_business_runtime.build_prepared_job_runtime",
                        lambda *_a, **_k: jobs)

    def start_app(**kwargs):
        seen.update(kwargs)
        return web

    stopped = threading.Event(); stopped.set()
    run(stopped, load_credentials_fn=lambda: None, start_business_app_fn=start_app,
        production_handoff=ProductionJobHandoff(old_owner_stopped=True,
                                                jobs_to_start=frozenset({"inventory_daily"})),
        production_services=BusinessJobServices(lambda: None, lambda: None, lambda: None,
                                                lambda *a, **k: None),
        business_operations_factory=factory)
    assert seen["business_operations_factory"] is factory


def test_standalone_handoff_supplies_operations_and_shared_source_history(monkeypatch, tmp_path):
    from mobile_app import runner, standalone_handoff
    from mobile_app.source_activity import prepared_shared_source_history

    path = tmp_path / "handoff.json"
    path.write_text(json.dumps({
        "old_owner_stopped": True, "jobs_to_start": ["inventory_daily"], "order_poll_policy_reviewed": False,
        "previous_order_poll_at": None, "live_repricing_approved": False,
        "purchase_intake_approved": False, "app_workflows_approved": False, "reviewed_by": "owner",
        "reviewed_at": "2026-11-16"}), encoding="utf-8")
    monkeypatch.setenv("INVENTORYIQ_HANDOFF_FILE", str(path))
    monkeypatch.setattr("signal.signal", lambda *_: None)
    seen = {}
    monkeypatch.setattr(runner, "run", lambda stop, **kwargs: seen.update(kwargs))
    standalone_handoff.main()
    assert seen["business_operations_factory"] is standalone_handoff.business_operations_factory
    assert seen["source_history_factory"] is prepared_shared_source_history
    assert seen["business_purchase_intake_factory"] is None

    seen.clear()
    monkeypatch.delenv("INVENTORYIQ_HANDOFF_FILE")
    monkeypatch.setattr(runner, "main", lambda: seen.update(plain=True))
    standalone_handoff.main()
    assert seen == {"plain": True}


def test_standalone_factory_binds_the_existing_services(monkeypatch):
    from mobile_app.standalone_handoff import business_operations_factory
    from services.daily_sync import run_daily_sync
    from services.inventory_service import retry_inventory_sheet_sync
    from services.stockx_order_sheet_sync import sync_stockx_payout_ready_orders

    engine = SimpleNamespace()
    operations = business_operations_factory(engine)
    try:
        assert operations.engine is engine and operations.scope == "business"
        assert operations.services.daily_sync is run_daily_sync
        assert operations.services.order_sync is sync_stockx_payout_ready_orders
        assert operations.services.retry_sheet is retry_inventory_sheet_sync
        assert operations.services.reconcile is reconcile_sheet_to_db
        assert operations.services.link_listings is link_stockx_listings
        assert operations.services.link_manually is link_listing_manually
    finally:
        operations.close()
