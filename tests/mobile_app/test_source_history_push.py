"""Shared source outcome and push intents commit together in local PostgreSQL."""

from datetime import datetime, timezone
import hashlib
import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url, select, text
from sqlalchemy.pool import StaticPool

from mobile_app.push_delivery import PushDeliveryStore
from mobile_app.source_push import prepared_shared_source_history_with_push
from services.database_tables import activity_events, push_deliveries, push_subscriptions, source_scan_history


POSTGRES_URL = os.getenv("TEST_POSTGRES_DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(not POSTGRES_URL, reason="local PostgreSQL test URL is not configured")
OWNER = "source-owner"
CONSENTED = "https://web.push.apple.com/consented-source"
ACTIONABLE_ONLY = "https://web.push.apple.com/actionable-source"


def local_url():
    parsed = make_url(POSTGRES_URL)
    if (parsed.get_backend_name() != "postgresql" or parsed.host != "127.0.0.1"
            or parsed.port != 5432 or parsed.username != "inventoryiq"
            or parsed.password != "local-development-only"
            or not (parsed.database or "").startswith("inventoryiq")):
        pytest.fail("Use a disposable local inventoryiq PostgreSQL database")
    return POSTGRES_URL


@pytest.fixture
def prepared():
    engine = create_engine(local_url(), poolclass=StaticPool)
    with engine.begin() as connection:
        connection.exec_driver_sql("""CREATE TEMP TABLE source_scan_history (
            sequence BIGSERIAL PRIMARY KEY, id TEXT NOT NULL UNIQUE,
            source TEXT NOT NULL, category TEXT, status TEXT NOT NULL,
            started_at TEXT NOT NULL, finished_at TEXT, result_json TEXT
        ) ON COMMIT PRESERVE ROWS""")
        connection.exec_driver_sql("""CREATE TEMP TABLE activity_events (
            id BIGSERIAL PRIMARY KEY, event_key TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL, status TEXT NOT NULL, severity TEXT NOT NULL,
            title TEXT NOT NULL, summary TEXT NOT NULL, detail TEXT,
            action_url TEXT, occurred_at TEXT NOT NULL, read_at TEXT
        ) ON COMMIT PRESERVE ROWS""")
        connection.exec_driver_sql("""CREATE TEMP TABLE push_subscriptions (
            id TEXT PRIMARY KEY, endpoint TEXT NOT NULL UNIQUE, owner TEXT NOT NULL,
            p256dh TEXT NOT NULL, auth TEXT NOT NULL, active BOOLEAN NOT NULL,
            routine_enabled BOOLEAN NOT NULL, category_preferences TEXT, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        ) ON COMMIT PRESERVE ROWS""")
        connection.exec_driver_sql("""CREATE TEMP TABLE push_deliveries (
            event_id BIGINT NOT NULL, subscription_id TEXT NOT NULL,
            owner TEXT NOT NULL, subscription_version TEXT NOT NULL,
            state TEXT NOT NULL, attempts INTEGER NOT NULL,
            available_at TEXT NOT NULL, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL, status_code INTEGER,
            PRIMARY KEY (event_id, subscription_id)
        ) ON COMMIT PRESERVE ROWS""")
        timestamp = datetime.now(timezone.utc).isoformat()
        for endpoint, routine in ((CONSENTED, True), (ACTIONABLE_ONLY, False)):
            connection.execute(push_subscriptions.insert().values(
                id=hashlib.sha256(endpoint.encode()).hexdigest(), endpoint=endpoint,
                owner=OWNER, p256dh="synthetic-public", auth="synthetic-auth",
                active=True, routine_enabled=routine,
                created_at=timestamp, updated_at=timestamp))

    class ForbiddenSender:
        def send_action(self, subscription):
            pytest.fail("Saving a source outcome attempted a network send")

    outbox = PushDeliveryStore(engine, owner=OWNER, sender=ForbiddenSender(), enabled=True,
                               routine_enabled=True,
                               approved_endpoints=frozenset({CONSENTED, ACTIONABLE_ONLY}))
    try:
        yield engine, outbox
    finally:
        engine.dispose()


def scan(source="launch"):
    return {"id": uuid4().hex, "source": source, "category": None,
            "status": "running", "started_at": datetime.now(timezone.utc).isoformat(),
            "result": None}


def saved_rows(engine, table):
    with engine.connect() as connection:
        return connection.execute(select(table)).mappings().all()


@pytest.mark.parametrize("source", ["launch", "brand_catalogue"])
def test_routine_completion_enqueues_only_consented_device_in_same_commit(prepared, source):
    engine, outbox = prepared
    history = prepared_shared_source_history_with_push(engine, owner=OWNER, outbox=outbox)
    item = scan(source)
    history.start(item)
    item.update(status="ready", result={"source": source, "items": [],
                                        "profitability_available": False})
    history.finish(item)
    history.finish(item)
    events = saved_rows(engine, activity_events)
    deliveries = saved_rows(engine, push_deliveries)
    assert saved_rows(engine, source_scan_history)[0]["status"] == "ready"
    assert len(events) == len(deliveries) == 1
    assert events[0]["status"] == "completed"
    assert deliveries[0]["subscription_id"] == hashlib.sha256(CONSENTED.encode()).hexdigest()
    assert deliveries[0]["event_id"] == events[0]["id"]


def test_failed_scan_is_actionable_for_both_reviewed_devices(prepared):
    engine, outbox = prepared
    history = prepared_shared_source_history_with_push(engine, owner=OWNER, outbox=outbox)
    item = scan("brand_catalogue")
    history.start(item)
    item.update(status="unavailable")
    history.finish(item)
    events = saved_rows(engine, activity_events)
    deliveries = saved_rows(engine, push_deliveries)
    assert events[0]["status"] == "failed" and len(deliveries) == 2
    assert {row["subscription_id"] for row in deliveries} == {
        hashlib.sha256(value.encode()).hexdigest() for value in (CONSENTED, ACTIONABLE_ONLY)}


def test_global_routine_switch_and_stored_opt_out_are_respected(prepared):
    engine, outbox = prepared
    outbox.routine_enabled = False
    history = prepared_shared_source_history_with_push(engine, owner=OWNER, outbox=outbox)
    item = scan()
    history.start(item)
    item.update(status="ready", result={"source": "launch", "items": [],
                                        "profitability_available": False})
    history.finish(item)
    assert len(saved_rows(engine, activity_events)) == 1
    assert saved_rows(engine, push_deliveries) == []

    outbox.routine_enabled = True
    second = scan()
    history.start(second)
    second.update(status="ready", result={"source": "launch", "items": [],
                                          "profitability_available": False})
    history.finish(second)
    assert len(saved_rows(engine, activity_events)) == 2
    assert saved_rows(engine, push_deliveries) == []

    with engine.begin() as connection:
        connection.execute(text("UPDATE push_subscriptions SET routine_enabled=false"))
    activated_history = prepared_shared_source_history_with_push(engine, owner=OWNER, outbox=outbox)
    third = scan()
    activated_history.start(third)
    third.update(status="ready", result={"source": "launch", "items": [],
                                         "profitability_available": False})
    activated_history.finish(third)
    assert len(saved_rows(engine, activity_events)) == 3
    assert saved_rows(engine, push_deliveries) == []


def test_push_enqueue_failure_preserves_history_and_activity_with_review_signal(prepared, monkeypatch):
    engine, outbox = prepared
    history = prepared_shared_source_history_with_push(engine, owner=OWNER, outbox=outbox)
    item = scan()
    history.start(item)
    item.update(status="unavailable")
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic enqueue interruption")
    monkeypatch.setattr("mobile_app.source_push.enqueue_activity_push", fail)
    history.finish(item)
    history.finish(item)
    assert saved_rows(engine, source_scan_history)[0]["status"] == "unavailable"
    events = saved_rows(engine, activity_events)
    assert len(events) == 2
    source_event = next(row for row in events if row["kind"] == "launch")
    alert_event = next(row for row in events if row["kind"] == "notification")
    assert source_event["status"] == "failed"
    assert alert_event["status"] == "needs_review"
    assert alert_event["event_key"] == f"push-enqueue:{source_event['id']}"
    assert "synthetic enqueue interruption" not in repr(events)
    assert saved_rows(engine, push_deliveries) == []


def test_successful_scan_survives_partial_push_insert_failure(prepared, monkeypatch):
    engine, outbox = prepared
    history = prepared_shared_source_history_with_push(engine, owner=OWNER, outbox=outbox)
    item = scan()
    history.start(item)
    item.update(status="ready", result={"source": "launch", "items": [],
                                        "profitability_available": False})
    from mobile_app import source_push
    original = source_push.enqueue_activity_push
    def partial(connection, **kwargs):
        assert original(connection, **kwargs) == 1
        raise RuntimeError("private provider detail")
    monkeypatch.setattr(source_push, "enqueue_activity_push", partial)
    history.finish(item)
    assert saved_rows(engine, source_scan_history)[0]["status"] == "ready"
    events = saved_rows(engine, activity_events)
    assert {event["status"] for event in events} == {"completed", "needs_review"}
    assert saved_rows(engine, push_deliveries) == []
    assert "private provider detail" not in repr(events)


def test_owner_and_reviewed_device_boundaries_fail_before_work(prepared):
    engine, outbox = prepared
    with pytest.raises(ValueError, match="owner-bound outbox"):
        prepared_shared_source_history_with_push(engine, owner="other-owner", outbox=outbox)
    unreviewed = PushDeliveryStore(engine, owner=OWNER, sender=outbox.sender, enabled=True)
    with pytest.raises(ValueError, match="reviewed push devices"):
        prepared_shared_source_history_with_push(engine, owner=OWNER, outbox=unreviewed)
    assert saved_rows(engine, source_scan_history) == []
