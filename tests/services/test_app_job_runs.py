"""Schedule slots survive retries and never silently repeat a business job."""

from datetime import datetime, timezone
import base64

import pytest
from sqlalchemy import create_engine, func, select
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from mobile_app.job_scheduler import JOB_NAMES, JobOutcome, JobResult, JobScheduler
from mobile_app.push_delivery import PushDeliveryStore, enqueue_activity_push
from mobile_app.push_subscriptions import PushSubscriptionStore
from services.app_job_runs import JobRunStore
from services.database_tables import activity_events, app_job_runs, metadata, push_deliveries


UTC = timezone.utc
SLOT = "inventory_daily:2026-11-14"


def outcome(status="succeeded", summary="No inventory changes."):
    return JobOutcome(SLOT, "inventory_daily", status,
                      datetime(2026, 11, 14, 13, 30, tzinfo=UTC),
                      datetime(2026, 11, 14, 13, 31, tzinfo=UTC),
                      summary=summary)


@pytest.fixture
def store(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'jobs.db').as_posix()}")
    metadata.create_all(engine)
    try:
        yield JobRunStore(engine)
    finally:
        engine.dispose()


def test_slot_is_claimed_once_even_after_new_store_instance(store):
    assert store.claim_slot(SLOT) is True
    assert JobRunStore(store.engine).claim_slot(SLOT) is False
    assert [row["slot_id"] for row in store.unresolved()] == [SLOT]
    with store.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(activity_events)) == 0


def test_completion_and_activity_commit_together_and_retry_is_exact(store):
    assert store.claim_slot(SLOT)
    done = outcome()
    store.finish(done)
    store.finish(done)
    assert store.unresolved() == []
    with store.engine.connect() as connection:
        row = connection.execute(select(app_job_runs)).mappings().one()
        event = connection.execute(select(activity_events)).mappings().one()
    assert row["status"] == "succeeded"
    assert row["summary"] == event["summary"] == "No inventory changes."
    assert event["event_key"] == f"job:{SLOT}"
    with pytest.raises(ValueError, match="conflicts"):
        store.finish(outcome("needs_review", "Different result"))
    with store.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(activity_events)) == 1


def test_event_write_failure_leaves_claim_unfinished_for_retry(store, monkeypatch):
    assert store.claim_slot(SLOT)
    import services.app_job_runs as module
    real_record = module.record_activity
    monkeypatch.setattr(module, "record_activity", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("write failed")))
    with pytest.raises(RuntimeError, match="write failed"):
        store.finish(outcome())
    assert [row["slot_id"] for row in store.unresolved()] == [SLOT]
    with store.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(activity_events)) == 0
    monkeypatch.setattr(module, "record_activity", real_record)
    store.finish(outcome())
    assert store.unresolved() == []


def test_invalid_slot_and_unclaimed_completion_are_rejected(store):
    for slot_id in ("inventory_daily:bad", "stockx_orders:2026-11-14T13:00:00+01:00", "unknown:2026-11-14"):
        with pytest.raises(ValueError):
            store.claim_slot(slot_id)
    with pytest.raises(ValueError, match="not claimed"):
        store.finish(outcome())


def test_relative_order_claim_anchors_restart_spacing_even_if_unresolved(store):
    assert store.last_claimed_at("stockx_orders") is None
    slot = "stockx_orders:2026-11-14T12:34:56.123+00:00"
    assert store.claim_slot(slot) is True
    claimed = store.last_claimed_at("stockx_orders")
    assert claimed is not None and claimed.tzinfo == UTC
    assert 0 <= (datetime.now(UTC) - claimed).total_seconds() < 5
    assert [row["slot_id"] for row in store.unresolved()] == [slot]
    with pytest.raises(ValueError, match="Unknown"):
        store.last_claimed_at("other")


def test_scheduler_persists_one_outcome_across_restart(store):
    now = datetime(2026, 11, 14, 12, 1, tzinfo=UTC)
    calls = []
    callbacks = {name: (lambda name=name: (
        calls.append(name), JobResult("succeeded", "No new orders.")
    )[1]) for name in JOB_NAMES}
    def scheduler():
        return JobScheduler(callbacks, claim_slot=store.claim_slot,
                            outcome_sink=store.finish, clock=lambda: now)
    assert len(scheduler().tick()) == 1
    assert scheduler().tick() == ()
    assert calls == ["stockx_orders"]
    with store.engine.connect() as connection:
        event = connection.execute(select(activity_events)).mappings().one()
    assert event["kind"] == "stockx_orders"
    assert event["summary"] == "No new orders."


def test_ambiguous_crash_claim_requires_stopped_owner_and_becomes_review_event(store):
    assert store.claim_slot(SLOT)
    with pytest.raises(ValueError, match="former schedule owner"):
        store.mark_unresolved_for_review(owner_stopped=False)
    assert [row["slot_id"] for row in store.unresolved()] == [SLOT]
    assert store.mark_unresolved_for_review(owner_stopped=True) == [SLOT]
    assert store.mark_unresolved_for_review(owner_stopped=True) == []
    assert store.unresolved() == []
    with store.engine.connect() as connection:
        event = connection.execute(select(activity_events)).mappings().one()
    assert event["status"] == "needs_review"
    assert "Check external systems" in event["summary"]
    with pytest.raises(ValueError, match="conflicts"):
        store.finish(outcome())


def test_actionable_enqueue_failure_preserves_completion_and_flags_alert_review(store):
    assert store.claim_slot(SLOT)
    calls = []
    def broken(connection, event_id):
        calls.append(event_id)
        raise RuntimeError("queue unavailable")
    failing = JobRunStore(store.engine, enqueue_actionable=broken)
    failing.finish(outcome("needs_review", "Review missing Sheet fields."))
    assert store.unresolved() == []
    with store.engine.connect() as connection:
        events = connection.execute(select(activity_events)).mappings().all()
        saved_run = connection.execute(select(app_job_runs)).mappings().one()
    assert saved_run["state"] == "finished" and saved_run["status"] == "needs_review"
    job_event = next(event for event in events if event["kind"] == "inventory_daily")
    assert {event["event_key"] for event in events} == {f"job:{SLOT}", f"push-enqueue:{job_event['id']}"}
    assert {event["status"] for event in events} == {"needs_review"}
    assert any(event["kind"] == "notification" for event in events)
    delivered = []
    retry = JobRunStore(store.engine, enqueue_actionable=lambda connection, event_id: delivered.append(event_id))
    retry.finish(outcome("needs_review", "Review missing Sheet fields."))
    retry.finish(outcome("needs_review", "Review missing Sheet fields."))
    assert calls == [1]
    assert delivered == [1, 1]  # The durable outbox dedupes by event/device.


def test_review_job_creates_one_device_intent_and_fake_dispatch(store):
    public = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    encode = lambda raw: base64.urlsafe_b64encode(raw).decode().rstrip("=")
    owner = "owner-subject"
    PushSubscriptionStore(store.engine).upsert(owner, {
        "endpoint": "https://web.push.apple.com/synthetic-test-endpoint",
        "keys": {"p256dh": encode(public), "auth": encode(b"0123456789abcdef")},
    })
    queued = JobRunStore(store.engine, enqueue_actionable=lambda connection, event_id:
                         enqueue_activity_push(connection, event_id=event_id, owner=owner))
    assert queued.claim_slot(SLOT)
    result = outcome("needs_review", "Review missing Sheet fields.")
    queued.finish(result)
    queued.finish(result)
    with store.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(push_deliveries)) == 1
    class FakeSender:
        def send_action(self, subscription):
            assert subscription["endpoint"].startswith("https://web.push.apple.com/")
            return type("Result", (), {"status": "accepted", "status_code": 201})()
    delivery = PushDeliveryStore(store.engine, owner=owner, sender=FakeSender(), enabled=True)
    assert delivery.dispatch_one() == "accepted"
    assert delivery.dispatch_one() == "idle"


def test_no_change_job_stays_in_activity_even_with_routine_consent(store):
    public = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    encode = lambda raw: base64.urlsafe_b64encode(raw).decode().rstrip("=")
    owner = "owner-subject"
    endpoint = "https://web.push.apple.com/routine-test-device"
    PushSubscriptionStore(store.engine).upsert(owner, {
        "endpoint": endpoint, "keys": {"p256dh": encode(public), "auth": encode(b"0123456789abcdef")},
    })
    PushSubscriptionStore(store.engine).set_routine(owner, endpoint, True)
    calls = []
    queued = JobRunStore(store.engine,
        enqueue_actionable=lambda connection, event_id: calls.append("actionable"),
        enqueue_routine=lambda connection, event_id: enqueue_activity_push(
            connection, event_id=event_id, owner=owner, routine_enabled=True))
    assert queued.claim_slot(SLOT)
    result = outcome("succeeded", "No inventory changes.")
    queued.finish(result)
    queued.finish(result)
    assert calls == []
    with store.engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(push_deliveries)) == 0
        event = connection.execute(select(activity_events)).mappings().one()
    assert event["summary"] == "No inventory changes."
    assert event["status"] == "succeeded"


def test_invalid_routine_callback_rejected_before_claim(store):
    with pytest.raises(ValueError, match="Routine notification enqueue"):
        JobRunStore(store.engine, enqueue_routine=True)
