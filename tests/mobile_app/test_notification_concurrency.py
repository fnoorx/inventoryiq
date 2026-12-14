"""Exercise notification deduplication across real PostgreSQL transactions."""

from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url

from mobile_app.push_delivery import enqueue_activity_push
from services.database_tables import activity_events, metadata, push_deliveries, push_subscriptions


URL = os.getenv("TEST_POSTGRES_DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(not URL, reason="local TEST_POSTGRES_DATABASE_URL is not configured")


@pytest.fixture
def database():
    parsed = make_url(URL)
    if (parsed.get_backend_name() != "postgresql" or parsed.host != "127.0.0.1"
            or parsed.port != 5432 or parsed.username != "inventoryiq"
            or parsed.password != "local-development-only"
            or not (parsed.database or "").startswith("inventoryiq")):
        pytest.fail("Use a disposable local inventoryiq PostgreSQL database.")
    # A unique retained schema means no operation can drop or change another
    # test's tables or any pre-existing database records.
    schema = "notification_test_" + uuid4().hex
    admin = create_engine(parsed)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    admin.dispose()
    engine = create_engine(parsed, connect_args={"options": f"-csearch_path={schema}"})
    metadata.create_all(engine, tables=[activity_events, push_subscriptions, push_deliveries])
    registered = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    with engine.begin() as connection:
        connection.execute(push_subscriptions.insert().values(
            id="a" * 64, endpoint="https://fcm.googleapis.com/test", owner="owner",
            p256dh="key", auth="auth", active=True, routine_enabled=False,
            created_at=registered, updated_at=registered))
    yield engine
    engine.dispose()


def insert_issue(connection, key):
    return connection.execute(activity_events.insert().values(
        event_key=key, kind="inventory_daily", status="needs_review", severity="warning",
        title="Sync", summary="Sheet changed", detail=None, action_url="/operations",
        occurred_at=datetime.now(timezone.utc).isoformat(timespec="microseconds"),
    ).returning(activity_events.c.id)).scalar_one()


def test_reverse_id_commit_order_suppresses_duplicate(database):
    with database.connect() as older, database.connect() as newer:
        older_tx, newer_tx = older.begin(), newer.begin()
        first = insert_issue(older, "older-id")
        second = insert_issue(newer, "newer-id")
        assert first < second
        assert enqueue_activity_push(newer, event_id=second, owner="owner") == 1
        newer_tx.commit()
        assert enqueue_activity_push(older, event_id=first, owner="owner") == 0
        older_tx.commit()
    with database.connect() as connection:
        assert connection.execute(select(push_deliveries.c.event_id)).scalars().all() == [second]


def test_rolled_back_alert_does_not_suppress_later_issue(database):
    with database.connect() as connection:
        transaction = connection.begin()
        failed = insert_issue(connection, "rolled-back")
        assert enqueue_activity_push(connection, event_id=failed, owner="owner") == 1
        transaction.rollback()
    with database.begin() as connection:
        committed = insert_issue(connection, "committed")
        assert enqueue_activity_push(connection, event_id=committed, owner="owner") == 1
    with database.connect() as connection:
        assert connection.execute(select(push_deliveries.c.event_id)).scalars().all() == [committed]
