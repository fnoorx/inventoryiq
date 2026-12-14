"""Saved source outcomes and Activity commit together in the isolated DB."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select

from mobile_app.source_activity import record_source_outcome
from mobile_app.source_history import IsolatedSourceHistory
from services.database_schema import ensure_database_schema
from services.database_tables import activity_events, source_scan_history


@pytest.fixture
def history(tmp_path):
    path = tmp_path / "source-activity.sqlite3"
    ensure_database_schema(path)
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    yield IsolatedSourceHistory(
        engine, scope="isolated_test", test_database_path=path,
        activity_recorder=record_source_outcome,
    )
    engine.dispose()


def scan(source="launch"):
    return {"id": uuid4().hex, "source": source, "category": None,
            "status": "running", "started_at": datetime.now(timezone.utc).isoformat(),
            "result": None, "message": None}


def test_completed_scan_saves_count_only_activity_and_is_idempotent(history):
    item = scan()
    history.start(item)
    item.update(status="ready", result={"source": "launch", "items": [{
        "name": "Bearer SECRET customer@example.com", "style_codes": ["TEST-001"],
        "listed_price_cad": "19.99",
    }], "profitability_available": False})
    history.finish(item)
    history.finish(item)
    with history.engine.connect() as connection:
        events = connection.execute(select(activity_events)).mappings().all()
        rows = connection.execute(select(source_scan_history)).mappings().all()
    assert len(events) == len(rows) == 1
    assert events[0]["event_key"] == f"source:{item['id']}"
    assert events[0]["status"] == "completed"
    assert "1 saved products" in events[0]["summary"]
    assert "SECRET" not in repr(events[0])
    assert "customer@example.com" not in repr(events[0])


def test_unavailable_scan_saves_generic_failure(history):
    item = scan("brand_catalogue")
    history.start(item)
    item.update(status="unavailable", message="Bearer SECRET customer@example.com")
    history.finish(item)
    with history.engine.connect() as connection:
        event = connection.execute(select(activity_events)).mappings().one()
    assert event["status"] == "failed"
    assert event["severity"] == "error"
    assert "SECRET" not in repr(event)
    assert "customer@example.com" not in repr(event)


def test_activity_failure_rolls_back_scan_completion(history):
    item = scan()
    history.start(item)
    item.update(status="ready", result={"source": "launch", "items": [],
                                        "profitability_available": False})
    history._activity_recorder = lambda *_: (_ for _ in ()).throw(RuntimeError("test failure"))
    with pytest.raises(RuntimeError, match="test failure"):
        history.finish(item)
    with history.engine.connect() as connection:
        row = connection.execute(select(source_scan_history)).mappings().one()
        events = connection.execute(select(activity_events)).all()
    assert row["status"] == "running"
    assert events == []
