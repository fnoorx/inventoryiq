"""Isolated activity persistence and the protected read endpoint."""

from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select, text

from mobile_app.activity import ActivityBrowser, ActivityUnavailable
from mobile_app.business_auth import protect_business
from mobile_app.server import create_app
from mobile_app.stock import sqlite_reader
from services.activity_events import ActivityStore
from services.database_tables import activity_events, metadata


def engine_for(path: Path):
    return create_engine(f"sqlite:///{path.as_posix()}")


def event(key, title="Sync completed"):
    return dict(event_key=key, kind="stockx_sync", status="succeeded", severity="info",
                title=title, summary="One order checked.", detail="No changes were needed.",
                action_url="/activity")


def test_activity_event_retry_is_idempotent_and_conflicts_are_rejected(tmp_path):
    engine = engine_for(tmp_path / "activity.db")
    metadata.create_all(engine)
    store = ActivityStore(engine)
    try:
        first = store.record(**event("sync:2026-11-14T09:00"))
        repeated = store.record(**event("sync:2026-11-14T09:00"))
        assert repeated == first
        assert first["id"] == 1
        assert first["occurred_at"].endswith("+00:00")
        with pytest.raises(ValueError, match="reused"):
            store.record(**event("sync:2026-11-14T09:00", title="Different outcome"))
        with engine.connect() as connection:
            assert connection.scalar(select(func.count()).select_from(activity_events)) == 1
    finally:
        engine.dispose()


def test_activity_write_can_share_and_rollback_job_transaction(tmp_path):
    engine = engine_for(tmp_path / "activity.db")
    metadata.create_all(engine)
    from services.activity_events import record_activity

    with pytest.raises(RuntimeError):
        with engine.begin() as connection:
            record_activity(connection, **event("job:rollback"))
            raise RuntimeError("job failed")
    with engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(activity_events)) == 0
    engine.dispose()


def test_activity_browser_newest_first_cursor_and_read_only(tmp_path):
    path = tmp_path / "activity.db"
    writer = engine_for(path)
    metadata.create_all(writer)
    store = ActivityStore(writer)
    for index in range(4):
        store.record(**event(f"job:{index}"))
    assert ActivityBrowser(writer).browse(limit=1)["events"][0]["id"] == 4
    assert store.record(**event("job:after-read"))["id"] == 5
    reader = sqlite_reader(path).engine
    try:
        browser = ActivityBrowser(reader)
        first = browser.browse(limit=2)
        assert [row["id"] for row in first["events"]] == [5, 4]
        assert first["next_after"] == 4
        assert set(first["events"][0]) == {
            "id", "kind", "status", "severity", "title", "summary", "detail",
            "occurred_at", "action_url", "read_at",
        }
        second = browser.browse(after=str(first["next_after"]), limit=2)
        assert [row["id"] for row in second["events"]] == [3, 2]
        assert second["next_after"] == 2
        assert [row["id"] for row in browser.browse(after="2")["events"]] == [1]
        assert browser.browse(after="1")["events"] == []
        with pytest.raises(ValueError, match="cursor"):
            browser.browse(after="1 OR 1=1")
        with pytest.raises(ValueError, match="1 to 50"):
            browser.browse(limit=51)
        with reader.begin() as connection, pytest.raises(Exception):
            connection.execute(text("INSERT INTO activity_events(event_key) VALUES ('bad')"))
    finally:
        reader.dispose()
        writer.dispose()


def test_missing_activity_table_fails_closed(tmp_path):
    engine = engine_for(tmp_path / "old.db")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE inventory_units (inventory_id TEXT PRIMARY KEY)"))
    try:
        with pytest.raises(ActivityUnavailable, match="not been activated"):
            ActivityBrowser(engine).browse()
        app = create_app(activity_browser=ActivityBrowser(engine))
        response = app.test_client().get("/api/activity")
        assert response.status_code == 503
        assert "not been activated" in response.get_json()["error"]
    finally:
        engine.dispose()


def test_activity_endpoint_requires_business_login_and_never_writes(tmp_path):
    engine = engine_for(tmp_path / "activity.db")
    metadata.create_all(engine)
    ActivityStore(engine).record(**event("job:ready"))
    app = create_app(activity_browser=ActivityBrowser(engine), inventory_mode="business_readonly")
    protect_business(app, origin="https://inventory.example", issuer="https://cognito-idp.ca-central-1.amazonaws.com/ca-central-1_Test",
                     client_id="ExampleClient123", allowed_emails=["owner@example.com"], session_key="x" * 64)
    try:
        client = app.test_client()
        assert client.get("/api/activity").status_code == 401
        with client.session_transaction() as session:
            session["business_user"] = "approved-sub"
            session["business_until"] = 4_102_444_800
        response = client.get("/api/activity")
        assert response.status_code == 200
        assert [row["id"] for row in response.get_json()["events"]] == [1]
        assert client.get("/api/activity?limit=0").status_code == 400
        assert client.get("/api/activity?unknown=1").status_code == 400
        assert client.get("/activity").status_code == 200
        with engine.connect() as connection:
            assert connection.scalar(select(func.count()).select_from(activity_events)) == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize("url", ["https://other.example/path", "//other.example", "/\\other", "/path#fragment"])
def test_activity_rejects_external_or_ambiguous_actions(tmp_path, url):
    engine = engine_for(tmp_path / "activity.db")
    metadata.create_all(engine)
    try:
        with pytest.raises(ValueError, match="same-origin"):
            ActivityStore(engine).record(**{**event("job:action"), "action_url": url})
    finally:
        engine.dispose()
