import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select

from mobile_app import feed_runtime
from mobile_app.runner import run
from mobile_app.feed_runtime import (
    REQUEST_QUEUE_ENV, RESULT_QUEUE_ENV, FeedScanPoller, configured_feed_trigger,
)
from mobile_app.feed_trigger import FeedScanBridge
from services.database_tables import activity_events, metadata


REQUEST = "https://sqs.ca-central-1.amazonaws.com/123456789012/feed-trigger-requests"
RESULT = "https://sqs.ca-central-1.amazonaws.com/123456789012/feed-trigger-results"
START = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)


class Queue:
    def __init__(self):
        self.sent, self.received = [], 0
        self.fail_receive = False

    def send_message(self, *, QueueUrl, MessageBody):
        self.sent.append((QueueUrl, MessageBody))

    def receive_message(self, *, QueueUrl, **_):
        self.received += 1
        if self.fail_receive:
            raise RuntimeError("queue down: secret-body")
        return {}

    def delete_message(self, **_):
        pass


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'feed.sqlite3'}")
    metadata.create_all(engine, tables=[activity_events])
    yield engine
    engine.dispose()


def bridge(engine, queue=None, clock=None):
    return FeedScanBridge(engine=engine, client=queue or Queue(), request_url=REQUEST, result_url=RESULT,
                         now=clock)


# --- configuration -------------------------------------------------------------

def test_no_config_disables_feed_without_building_a_client(engine, monkeypatch):
    monkeypatch.setattr(feed_runtime, "_sqs_clients", lambda: pytest.fail("no client without both queues"))
    assert configured_feed_trigger(engine, environment={}) is None
    assert configured_feed_trigger(engine, environment={REQUEST_QUEUE_ENV: "  ", RESULT_QUEUE_ENV: ""}) is None


@pytest.mark.parametrize("environment", [
    {REQUEST_QUEUE_ENV: REQUEST},
    {RESULT_QUEUE_ENV: RESULT},
    {REQUEST_QUEUE_ENV: REQUEST, RESULT_QUEUE_ENV: REQUEST},                       # not distinct
    {REQUEST_QUEUE_ENV: REQUEST, RESULT_QUEUE_ENV: "http://example.test/queue"},   # not a regional queue
])
def test_partial_or_invalid_config_disables_feed_and_warns(engine, monkeypatch, caplog, environment):
    monkeypatch.setattr(feed_runtime, "_sqs_clients", lambda: pytest.fail("no client for a bad config"))
    with caplog.at_level(logging.WARNING, logger="mobile_app.feed_runtime"):
        assert configured_feed_trigger(engine, environment=environment) is None
    assert "FEED scan is disabled" in caplog.text


def test_both_queues_build_the_real_bridge_with_the_injected_client(engine):
    queue = Queue()
    built = configured_feed_trigger(engine, environment={REQUEST_QUEUE_ENV: REQUEST, RESULT_QUEUE_ENV: RESULT},
                                   client_factory=lambda: queue)
    assert isinstance(built, FeedScanBridge) and built.engine is engine and built.client is queue
    assert (built.request_url, built.result_url) == (REQUEST, RESULT)


def test_default_sqs_clients_are_split_by_timeout(monkeypatch):
    import boto3
    created = []
    monkeypatch.setattr(boto3, "client", lambda service, **kw: created.append((service, kw)) or SimpleNamespace(
        send_message=lambda **_: "sent", receive_message=lambda **_: "received", delete_message=lambda **_: "deleted"))
    clients = feed_runtime._sqs_clients()
    assert [name for name, _ in created] == ["sqs", "sqs"]
    send_config, receive_config = (kw["config"] for _, kw in created)
    assert send_config.read_timeout < 20 < receive_config.read_timeout   # long poll needs a longer read timeout
    assert (clients.send_message(), clients.receive_message(), clients.delete_message()) == (
        "sent", "received", "deleted")


# --- poller --------------------------------------------------------------------

def wait_for(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


def test_poller_requires_a_bridge_and_a_sane_interval(engine):
    with pytest.raises(ValueError):
        FeedScanPoller(object())
    with pytest.raises(ValueError):
        FeedScanPoller(bridge(engine), interval=0)


def test_poller_polls_repeatedly_and_stops_on_close(engine):
    queue = Queue()
    poller = FeedScanPoller(bridge(engine, queue), interval=0.01, max_backoff=0.05)
    poller.start()
    assert wait_for(lambda: queue.received >= 3)
    assert poller.close() is True
    assert not poller._thread.is_alive()
    seen = queue.received
    time.sleep(0.05)
    assert queue.received == seen and poller.errors == 0
    with pytest.raises(RuntimeError):
        poller.start()


def test_poller_counts_logs_and_survives_errors_without_leaking_messages(engine, caplog):
    queue = Queue()
    queue.fail_receive = True
    poller = FeedScanPoller(bridge(engine, queue), interval=0.01, max_backoff=0.05)
    with caplog.at_level(logging.WARNING, logger="mobile_app.feed_runtime"):
        poller.start()
        assert wait_for(lambda: poller.errors >= 3)
        queue.fail_receive = False
        before = poller.errors
        assert wait_for(lambda: poller.cycles > before + 2)    # recovered and still looping
        poller.close()
    assert poller.last_error == "FeedTriggerError"
    assert "secret-body" not in caplog.text and "FeedTriggerError" in caplog.text


def test_a_failing_sweep_does_not_stop_result_polling(engine):
    queue = Queue()
    real = bridge(engine, queue)
    real.sweep = Mock(side_effect=RuntimeError("db hiccup"))
    poller = FeedScanPoller(real, interval=0.01, max_backoff=0.05)
    poller.start()
    assert wait_for(lambda: queue.received >= 2 and poller.errors >= 2)
    poller.close()


def test_poller_sweep_persists_not_started_for_an_offline_pc(engine):
    class Clock:
        value = START

        def __call__(self):
            return self.value

    clock = Clock()
    queue = Queue()
    real = bridge(engine, queue, clock)
    request_id = uuid4().hex
    assert real.start(owner="owner", request_id=request_id)["status"] == "pending"
    clock.value = START + timedelta(seconds=120)
    poller = FeedScanPoller(real, interval=0.01, max_backoff=0.05)
    poller.start()

    def settled():
        with engine.connect() as connection:
            return connection.execute(select(activity_events.c.event_key).where(
                activity_events.c.event_key == f"feed:{request_id}:not_started")).first() is not None

    assert wait_for(settled)
    poller.close()
    assert real.status(owner="owner")["scan"]["status"] == "not_started"


# --- runner / handoff plumbing ---------------------------------------------------

def runner_settings(monkeypatch):
    monkeypatch.setenv("INVENTORYIQ_RUNTIME", "standalone")
    monkeypatch.setenv("PHONE_APP_ENABLED", "1")
    monkeypatch.setenv("CREDENTIALS_BACKEND", "aws")
    for name in ("INVENTORYIQ_JOBS_ENABLED", "INVENTORYIQ_PUSH_ENABLED"):
        monkeypatch.delenv(name, raising=False)


def test_runner_starts_the_poller_only_when_feed_is_configured_and_stops_it(engine, monkeypatch):
    runner_settings(monkeypatch)
    queue = Queue()
    calls = []
    web = SimpleNamespace(close=lambda: calls.append("web closed"), feed_trigger=bridge(engine, queue))
    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()
    run(stop, load_credentials_fn=lambda: None, start_business_app_fn=lambda **_: web)
    seen = queue.received
    assert seen >= 1 and calls == ["web closed"]
    time.sleep(0.05)
    assert queue.received == seen                              # stopped at shutdown
    # No bridge: nothing polls.
    plain = SimpleNamespace(close=lambda: calls.append("plain closed"))
    stopped = threading.Event(); stopped.set()
    threads = threading.active_count()
    run(stopped, load_credentials_fn=lambda: None, start_business_app_fn=lambda **_: plain)
    assert threading.active_count() <= threads and calls[-1] == "plain closed"


def test_runner_passes_the_feed_factory_to_the_business_app_and_rejects_a_setting(monkeypatch):
    runner_settings(monkeypatch)
    seen = {}
    factory = lambda engine: None
    stopped = threading.Event(); stopped.set()
    run(stopped, load_credentials_fn=lambda: None, feed_trigger_factory=factory,
        start_business_app_fn=lambda **options: seen.update(options) or SimpleNamespace(close=lambda: None))
    assert seen == {"feed_trigger_factory": factory}
    with pytest.raises(ValueError, match="factory"):
        run(stopped, load_credentials_fn=lambda: pytest.fail("credentials"), feed_trigger_factory="yes")


def test_standalone_handoff_factory_reads_the_queue_settings(engine, monkeypatch):
    from mobile_app.standalone_handoff import feed_trigger_factory
    monkeypatch.delenv(REQUEST_QUEUE_ENV, raising=False)
    monkeypatch.delenv(RESULT_QUEUE_ENV, raising=False)
    assert feed_trigger_factory(engine) is None
    monkeypatch.setenv(REQUEST_QUEUE_ENV, REQUEST)
    assert feed_trigger_factory(engine) is None                  # partial
    monkeypatch.setenv(RESULT_QUEUE_ENV, RESULT)
    monkeypatch.setattr(feed_runtime, "_sqs_clients", lambda: Queue())
    built = feed_trigger_factory(engine)
    assert isinstance(built, FeedScanBridge) and built.engine is engine


def test_business_app_registers_feed_routes_only_for_a_bridge_on_its_engine(monkeypatch):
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

    runtime = business.start_business_app()                   # no optional factory was provided
    assert captured["feed_trigger"] is None and runtime.feed_trigger is None
    runtime.close()

    runtime = business.start_business_app(feed_trigger_factory=lambda _engine: None)   # not configured
    assert captured["feed_trigger"] is None
    runtime.close()

    fake = object.__new__(FeedScanBridge)
    fake.engine = engine
    runtime = business.start_business_app(feed_trigger_factory=lambda _engine: fake)
    try:
        assert captured["feed_trigger"] is fake and runtime.feed_trigger is fake
    finally:
        runtime.close()

    other = object.__new__(FeedScanBridge)
    other.engine = SimpleNamespace()
    with pytest.raises(ValueError, match="shared PostgreSQL engine"):
        business.start_business_app(feed_trigger_factory=lambda _engine: other)
    with pytest.raises(ValueError, match="factory"):
        business.start_business_app(feed_trigger_factory="yes")
