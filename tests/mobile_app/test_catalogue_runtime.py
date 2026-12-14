"""Business-scope catalogue bridge, its poller and handoff wiring, with fakes and synthetic databases only."""

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url, select
from sqlalchemy.pool import StaticPool

from mobile_app import catalogue_runtime
from mobile_app.catalogue_bridge import (
    BusinessCatalogueBridge, CatalogueBridge, CatalogueWorker, IsolatedCatalogueBridge,
)
from mobile_app.catalogue_runtime import (
    REQUEST_QUEUE_ENV, RESULT_QUEUE_ENV, CatalogueDeliveryPoller, configured_catalogue_bridge,
)
from mobile_app.runner import run
from services.database_tables import activity_events, metadata


REQUEST = "https://sqs.ca-central-1.amazonaws.com/123456789012/catalogue-requests"
RESULT = "https://sqs.ca-central-1.amazonaws.com/123456789012/catalogue-results"
POSTGRES_URL = os.getenv("TEST_POSTGRES_DATABASE_URL", "").strip()


class FakeQueues:
    def __init__(self):
        self.messages = {REQUEST: [], RESULT: []}
        self.received = 0
        self.fail_receive = False

    def send_message(self, *, QueueUrl, MessageBody):
        self.messages[QueueUrl].append({"Body": MessageBody, "ReceiptHandle": str(uuid4())})

    def receive_message(self, *, QueueUrl, **_options):
        if QueueUrl == RESULT:
            self.received += 1
            if self.fail_receive:
                raise RuntimeError("queue down: secret-body")
        messages = self.messages[QueueUrl]
        return {"Messages": messages[:1]} if messages else {}

    def delete_message(self, *, QueueUrl, ReceiptHandle):
        self.messages[QueueUrl] = [row for row in self.messages[QueueUrl] if row["ReceiptHandle"] != ReceiptHandle]


class SqliteBusinessBridge(BusinessCatalogueBridge):
    """Synthetic SQLite stand-in: skips only the PostgreSQL dialect check, keeps every other behaviour."""

    def __init__(self, **kwargs):
        CatalogueBridge.__init__(self, **kwargs)


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'catalogue.sqlite3'}")
    metadata.create_all(engine, tables=[activity_events])
    yield engine
    engine.dispose()


def make_bridge(engine, queue=None, now=None):
    return SqliteBusinessBridge(engine=engine, client=queue or FakeQueues(), request_url=REQUEST,
                                result_url=RESULT, now=now)


def snapshot(tmp_path):
    directory = tmp_path / "feed"
    directory.mkdir()
    when = "2026-11-15T10:00:00"
    (directory / "catalogue_snapshot.json").write_text(json.dumps({
        "saved_at": when,
        "products": {"shoe": {"product": "Sample shoe", "style_codes": ["STYLE-1"],
                              "price": "CAD $100.00", "link": "https://ca.feed.store.example.test/shoe"}},
    }), encoding="utf-8")
    (directory / "new_products.json").write_text(json.dumps({
        "saved_at": when, "new_products": {}, "price_changes": []}), encoding="utf-8")
    return directory


def events(engine):
    with engine.connect() as connection:
        return connection.execute(select(activity_events).order_by(activity_events.c.id)).mappings().all()


def worker_for(queue, directory, profit=35.25):
    def check(discount, *, products):
        item = SimpleNamespace(style_code="STYLE-1", product="Sample shoe", best_size="9W", estimated_profit=profit)
        return SimpleNamespace(scanned_style_codes=1, stockx_error_style_codes=[],
                               unresolved_style_codes=[], candidates=[item])
    return CatalogueWorker(client=queue, request_url=REQUEST, result_url=RESULT, snapshot_directory=directory,
                           load_token=lambda: None, check=check)


# --- configuration ---------------------------------------------------------------

def test_no_or_partial_or_invalid_config_disables_catalogue_without_a_client(engine, monkeypatch, caplog):
    monkeypatch.setattr(catalogue_runtime, "_sqs_clients", lambda: pytest.fail("no client without valid queues"))
    assert configured_catalogue_bridge(engine, environment={}) is None
    assert configured_catalogue_bridge(engine, environment={REQUEST_QUEUE_ENV: " ", RESULT_QUEUE_ENV: ""}) is None
    for environment in ({REQUEST_QUEUE_ENV: REQUEST}, {RESULT_QUEUE_ENV: RESULT},
                        {REQUEST_QUEUE_ENV: REQUEST, RESULT_QUEUE_ENV: REQUEST},
                        {REQUEST_QUEUE_ENV: REQUEST, RESULT_QUEUE_ENV: "http://example.test/q"}):
        with caplog.at_level(logging.WARNING, logger="mobile_app.catalogue_runtime"):
            assert configured_catalogue_bridge(engine, environment=environment) is None
    assert "Catalogue checks are disabled" in caplog.text


def test_valid_queues_with_a_non_postgres_engine_are_refused(engine):
    with pytest.raises(ValueError, match="PostgreSQL"):
        configured_catalogue_bridge(engine, environment={REQUEST_QUEUE_ENV: REQUEST, RESULT_QUEUE_ENV: RESULT},
                                    client_factory=FakeQueues)


def test_valid_queues_on_postgres_engine_build_the_business_bridge():
    pg_engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    queue = FakeQueues()
    built = configured_catalogue_bridge(pg_engine, environment={REQUEST_QUEUE_ENV: REQUEST, RESULT_QUEUE_ENV: RESULT},
                                        client_factory=lambda: queue)
    assert isinstance(built, BusinessCatalogueBridge) and built.engine is pg_engine and built.client is queue
    assert (built.request_url, built.result_url) == (REQUEST, RESULT) and built.scope == "business"


def test_isolated_bridge_keeps_its_guards(engine, tmp_path):
    with pytest.raises(ValueError, match="isolated"):
        IsolatedCatalogueBridge(engine=engine, scope="business", test_database_path=tmp_path / "x",
                                client=FakeQueues(), request_url=REQUEST, result_url=RESULT)


# --- same journal/exactly-once semantics through the business class -----------------

def test_round_trip_is_activity_only_and_redelivery_is_idempotent(engine, tmp_path):
    queue = FakeQueues()
    bridge = make_bridge(engine, queue)
    worker = worker_for(queue, snapshot(tmp_path))
    request_id = uuid4().hex
    assert bridge.submit(owner="owner", request_id=request_id, style_code="STYLE-1",
                         discount_percent="20") == {"request_id": request_id, "status": "queued"}
    assert worker.poll_once() == "completed"
    result = dict(queue.messages[RESULT][0])
    assert bridge.poll_once() == "completed"
    saved = events(engine)
    assert [row["status"] for row in saved] == ["started", "completed"] and "35.25" in saved[1]["summary"]
    assert bridge.status(owner="owner", request_id=request_id)["candidate"]["estimated_profit_cad"] == "35.25"
    assert bridge.status(owner="someone-else", request_id=request_id) is None
    queue.messages[RESULT].append(result)            # SQS redelivery after the Activity commit
    assert bridge.poll_once() == "completed" and len(events(engine)) == 2
    changed = json.loads(result["Body"])
    changed["candidate"]["estimated_profit_cad"] = "99.00"
    queue.messages[RESULT].append({"Body": json.dumps(changed), "ReceiptHandle": "r2"})
    assert bridge.poll_once() == "needs_review"      # a different result for the same ID is reviewed, not applied
    assert bridge.status(owner="owner", request_id=request_id)["status"] == "needs_review"
    assert queue.messages == {REQUEST: [], RESULT: []}


def test_resubmitting_an_id_never_resends_and_changed_details_conflict(engine):
    queue = FakeQueues()
    bridge = make_bridge(engine, queue)
    request_id = uuid4().hex
    bridge.submit(owner="owner", request_id=request_id, style_code="STYLE-1", discount_percent="0")
    assert bridge.submit(owner="owner", request_id=request_id, style_code="STYLE-1",
                         discount_percent="0")["status"] == "submission_unknown"
    assert len(queue.messages[REQUEST]) == 1
    with pytest.raises(ValueError, match="reused"):
        bridge.submit(owner="owner", request_id=request_id, style_code="STYLE-2", discount_percent="0")


def test_sweep_cursor_marks_only_expired_unfinished_requests_once(engine):
    now = datetime.now(timezone.utc)
    clock = [now]
    bridge = make_bridge(engine, now=lambda: clock[0])
    request_id = uuid4().hex
    bridge.submit(owner="owner", request_id=request_id, style_code="STYLE-1", discount_percent="0")
    assert bridge.sweep()["reviewed"] == 0           # not expired yet
    clock[0] = now + timedelta(minutes=11)
    assert bridge.sweep()["reviewed"] == 1
    assert bridge.sweep()["reviewed"] == 0           # one timeout, never repeated
    assert bridge.status(owner="owner", request_id=request_id)["status"] == "needs_review"


# --- poller --------------------------------------------------------------------------

def wait_for(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


def test_poller_requires_the_business_bridge(engine):
    with pytest.raises(ValueError):
        CatalogueDeliveryPoller(object())
    with pytest.raises(ValueError):
        CatalogueDeliveryPoller(make_bridge(engine), interval=0)


def test_poller_delivers_sweeps_survives_errors_and_stops(engine, caplog):
    queue = FakeQueues()
    now = datetime.now(timezone.utc)
    clock = [now]
    bridge = make_bridge(engine, queue, now=lambda: clock[0])
    request_id = uuid4().hex
    bridge.submit(owner="owner", request_id=request_id, style_code="STYLE-1", discount_percent="0")
    clock[0] = now + timedelta(minutes=11)
    queue.fail_receive = True                        # the sweep must still run while the queue is down
    poller = CatalogueDeliveryPoller(bridge, interval=0.01, max_backoff=0.05)
    with caplog.at_level(logging.WARNING, logger="mobile_app.feed_runtime"):
        poller.start()
        assert wait_for(lambda: poller.errors >= 2)
        assert bridge.status(owner="owner", request_id=request_id)["status"] == "needs_review"
        queue.fail_receive = False
        before = poller.errors
        assert wait_for(lambda: poller.cycles > before + 2)
        assert poller.close() is True
    assert "secret-body" not in caplog.text and poller._thread.name == "inventoryiq-catalogue-poll"
    seen = queue.received
    time.sleep(0.05)
    assert queue.received == seen


# --- runner / handoff / business plumbing ------------------------------------------------

def runner_settings(monkeypatch):
    monkeypatch.setenv("INVENTORYIQ_RUNTIME", "standalone")
    monkeypatch.setenv("PHONE_APP_ENABLED", "1")
    monkeypatch.setenv("CREDENTIALS_BACKEND", "aws")
    for name in ("INVENTORYIQ_JOBS_ENABLED", "INVENTORYIQ_PUSH_ENABLED"):
        monkeypatch.delenv(name, raising=False)


def test_runner_polls_only_with_a_catalogue_bridge_and_stops_it(engine, monkeypatch):
    runner_settings(monkeypatch)
    queue = FakeQueues()
    calls = []
    web = SimpleNamespace(close=lambda: calls.append("web closed"), catalogue_bridge=make_bridge(engine, queue))
    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()
    run(stop, load_credentials_fn=lambda: None, start_business_app_fn=lambda **_: web)
    seen = queue.received
    assert seen >= 1 and calls == ["web closed"]
    time.sleep(0.05)
    assert queue.received == seen
    plain = SimpleNamespace(close=lambda: calls.append("plain closed"))
    stopped = threading.Event()
    stopped.set()
    threads = threading.active_count()
    run(stopped, load_credentials_fn=lambda: None, start_business_app_fn=lambda **_: plain)
    assert threading.active_count() <= threads and calls[-1] == "plain closed"


def test_runner_passes_the_catalogue_factory_and_rejects_a_setting(monkeypatch):
    runner_settings(monkeypatch)
    seen = {}
    factory = lambda engine: None
    stopped = threading.Event()
    stopped.set()
    run(stopped, load_credentials_fn=lambda: None, catalogue_bridge_factory=factory,
        start_business_app_fn=lambda **options: seen.update(options) or SimpleNamespace(close=lambda: None))
    assert seen == {"catalogue_bridge_factory": factory}
    with pytest.raises(ValueError, match="factory"):
        run(stopped, load_credentials_fn=lambda: pytest.fail("credentials"), catalogue_bridge_factory="yes")


def test_standalone_handoff_factory_reads_the_catalogue_queue_settings(monkeypatch):
    from mobile_app.standalone_handoff import catalogue_bridge_factory
    pg_engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    monkeypatch.delenv(REQUEST_QUEUE_ENV, raising=False)
    monkeypatch.delenv(RESULT_QUEUE_ENV, raising=False)
    assert catalogue_bridge_factory(pg_engine) is None
    monkeypatch.setenv(REQUEST_QUEUE_ENV, REQUEST)
    assert catalogue_bridge_factory(pg_engine) is None                  # partial
    monkeypatch.setenv(RESULT_QUEUE_ENV, RESULT)
    monkeypatch.setattr(catalogue_runtime, "_sqs_clients", lambda: FakeQueues())
    built = catalogue_bridge_factory(pg_engine)
    assert isinstance(built, BusinessCatalogueBridge) and built.engine is pg_engine


def test_business_app_registers_catalogue_only_for_a_bridge_on_its_engine(monkeypatch):
    from services import credentials, database
    from mobile_app import business, market_queue, server
    import waitress

    monkeypatch.setenv("PHONE_APP_ENABLED", "1")
    monkeypatch.setenv("INVENTORYIQ_RUNTIME", "standalone")
    monkeypatch.setenv("CREDENTIALS_BACKEND", "aws")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://internal.example/inventory")
    monkeypatch.setenv("PHONE_PUBLIC_ORIGIN", "https://inventory.example.test")
    monkeypatch.setenv("PHONE_COGNITO_ISSUER", "https://cognito-idp.ca-central-1.amazonaws.com/ca-central-1_Test123")
    monkeypatch.setenv("PHONE_COGNITO_CLIENT_ID", "testclient123")
    monkeypatch.setenv("PHONE_ALLOWED_EMAILS", '["owner@example.test"]')
    monkeypatch.setenv("PHONE_SESSION_SECRET_ARN", "synthetic-secret-id")
    engine = SimpleNamespace(dispose=Mock())
    monkeypatch.setattr(database, "create_engine_for_url", lambda _: engine)
    monkeypatch.setattr(credentials, "_read_secret", lambda _: {"session_key": "synthetic-key-" * 8})
    monkeypatch.setattr(market_queue, "configured_market", lambda: None)
    captured = {}
    original = server.create_app
    monkeypatch.setattr(server, "create_app", lambda **kw: captured.update(kw) or original(**kw))
    monkeypatch.setattr(waitress, "create_server", lambda *_, **__: SimpleNamespace(
        run=lambda: None, close=lambda: None, asyncore=SimpleNamespace(close_all=lambda **_: None), _map={},
        task_dispatcher=SimpleNamespace(shutdown=lambda: None)))

    runtime = business.start_business_app()                 # no optional factory was provided
    assert captured["catalogue_bridge"] is None and runtime.catalogue_bridge is None
    runtime.close()
    runtime = business.start_business_app(catalogue_bridge_factory=lambda _engine: None)
    assert captured["catalogue_bridge"] is None
    runtime.close()

    fake = object.__new__(BusinessCatalogueBridge)
    fake.engine = engine
    runtime = business.start_business_app(catalogue_bridge_factory=lambda _engine: fake)
    try:
        assert captured["catalogue_bridge"] is fake and runtime.catalogue_bridge is fake
    finally:
        runtime.close()
    other = object.__new__(BusinessCatalogueBridge)
    other.engine = SimpleNamespace()
    with pytest.raises(ValueError, match="shared PostgreSQL engine"):
        business.start_business_app(catalogue_bridge_factory=lambda _engine: other)
    isolated = object.__new__(IsolatedCatalogueBridge)
    isolated.engine = engine
    with pytest.raises(ValueError, match="shared PostgreSQL engine"):
        business.start_business_app(catalogue_bridge_factory=lambda _engine: isolated)
    with pytest.raises(ValueError, match="factory"):
        business.start_business_app(catalogue_bridge_factory="yes")


# --- local PostgreSQL (temporary Activity table only) ----------------------------------

@pytest.mark.skipif(not POSTGRES_URL, reason="local TEST_POSTGRES_DATABASE_URL is not configured")
def test_postgres_round_trip_and_sweep_in_a_temporary_activity_table(tmp_path):
    parsed = make_url(POSTGRES_URL)
    if (parsed.get_backend_name() != "postgresql" or parsed.host != "127.0.0.1"
            or parsed.username != "inventoryiq" or parsed.password != "local-development-only"):
        pytest.fail("Use a disposable local inventoryiq PostgreSQL database")
    pg = create_engine(POSTGRES_URL, poolclass=StaticPool)       # one session keeps the temp table visible
    with pg.begin() as connection:
        connection.exec_driver_sql("""CREATE TEMP TABLE activity_events (
            id BIGSERIAL PRIMARY KEY, event_key TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL, status TEXT NOT NULL, severity TEXT NOT NULL,
            title TEXT NOT NULL, summary TEXT NOT NULL, detail TEXT,
            action_url TEXT, occurred_at TEXT NOT NULL, read_at TEXT
        ) ON COMMIT PRESERVE ROWS""")
    try:
        queue = FakeQueues()
        now = datetime.now(timezone.utc)
        clock = [now]
        bridge = BusinessCatalogueBridge(engine=pg, client=queue, request_url=REQUEST, result_url=RESULT,
                                         now=lambda: clock[0])
        worker = worker_for(queue, snapshot(tmp_path))
        done, stale = uuid4().hex, uuid4().hex
        bridge.submit(owner="owner", request_id=done, style_code="STYLE-1", discount_percent="0")
        assert worker.poll_once() == "completed" and bridge.poll_once() == "completed"
        bridge.submit(owner="owner", request_id=stale, style_code="STYLE-1", discount_percent="0")
        clock[0] = now + timedelta(minutes=11)
        assert bridge.sweep()["reviewed"] == 1 and bridge.sweep()["reviewed"] == 0
        assert bridge.status(owner="owner", request_id=done)["status"] == "completed"
        assert bridge.status(owner="owner", request_id=stale)["status"] == "needs_review"
    finally:
        pg.dispose()
