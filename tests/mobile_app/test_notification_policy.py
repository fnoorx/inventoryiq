"""Business notification choices and durable delivery use fake providers."""
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import update

from mobile_app.notification_policy import ALERTS, delivery_payload, notification_code
from mobile_app.web_push import WebPushSender
from services.activity_events import ActivityStore
from services.database_tables import activity_events
from tests.mobile_app.test_push_delivery import setup, rows, subscription


def saved(engine, key, *, kind="inventory_daily", status="needs_review", detail=None):
    return ActivityStore(engine).record(event_key=key, kind=kind, status=status,
        severity="warning", title="Sync", summary="Sheet changed", detail=detail)


@pytest.mark.parametrize("event,expected", [
    ({"kind": "stockx_orders", "status": "succeeded", "detail": "Recorded sales: 2\nUnmatched orders: 0"}, "sale"),
    ({"kind": "stockx_orders", "status": "succeeded", "detail": "Recorded sales: 0"}, None),
    ({"kind": "manual.stockx_orders", "status": "succeeded", "detail": "Recorded sales: 1"}, "sale"),
    ({"kind": "manual.stockx_orders", "status": "succeeded", "detail": "Recorded sales: 0"}, None),
    ({"kind": "inventory_daily", "status": "succeeded"}, None),
    ({"kind": "repricer_morning", "status": "skipped"}, None),
    ({"kind": "inventory.edited", "status": "completed"}, None),
    ({"kind": "inventory.edit_journal", "status": "needs_review"}, None),
    ({"kind": "inventory_daily", "status": "needs_review"}, "sync"),
    ({"kind": "repricer", "status": "needs_review"}, "repricer"),
    ({"kind": "stockx_orders", "status": "failed"}, "sync"),
    ({"kind": "activity.digest", "status": "completed"}, "digest"),
    ({"kind": "feed.scan", "status": "completed"}, "scan"),
    ({"kind": "feed.scan", "status": "failed"}, "scan_issue"),
    ({"kind": "catalogue.bulk", "status": "started"}, None),
])
def test_business_priority_and_no_change_suppression(event, expected):
    assert notification_code(event) == expected


def test_device_consent_silent_scan_and_sales_priority(setup):
    engine, store, devices, device, sender, clock = setup
    sale = saved(engine, "sale", kind="stockx_orders", status="succeeded", detail="Recorded sales: 1")
    assert store.enqueue(sale["id"]) == 1  # Sales do not need routine consent.
    scan = saved(engine, "scan", kind="feed.scan", status="completed")
    assert store.enqueue(scan["id"]) == 0
    devices.set_routine("owner-a", device["endpoint"], True)
    store.routine_enabled = True
    assert store.enqueue(scan["id"]) == 1
    assert ALERTS["scan"][2] is True and ALERTS["sale"][2] is False
    devices.set_routine("owner-a", device["endpoint"], False)
    assert store.dispatch_one(event_id=scan["id"], subscription_id=rows(engine)[1]["subscription_id"]) == "cancelled"


def test_category_choices_filter_new_and_queued_alerts_independently(setup):
    engine, store, devices, device, _, _ = setup
    endpoint = device["endpoint"]
    store.routine_enabled = True
    sync = saved(engine, "queued-sync")
    assert store.enqueue(sync["id"]) == 1
    devices.categories("owner-a", endpoint, change=("sync", False))
    devices.categories("owner-a", endpoint, change=("scan", True))
    assert store.dispatch_one() == "cancelled"
    assert store.enqueue(saved(engine, "new-sync", kind="stockx_orders")["id"]) == 0
    assert store.enqueue(saved(engine, "scan-on", kind="feed.scan", status="completed")["id"]) == 1
    assert store.enqueue(saved(engine, "digest-off", kind="activity.digest", status="completed")["id"]) == 0
    assert store.enqueue(saved(engine, "sale-on", kind="stockx_orders", status="succeeded",
                               detail="Recorded sales: 1")["id"]) == 1


def test_unchanged_issue_is_suppressed_until_recovery_or_hour_passes(setup):
    engine, store, _, _, _, _ = setup
    first = saved(engine, "first")
    assert store.enqueue(first["id"]) == 1
    for key in ("second", "third", "fourth"):
        assert store.enqueue(saved(engine, key)["id"]) == 0
    saved(engine, "recovered", status="succeeded")
    assert store.enqueue(saved(engine, "new-incident")["id"]) == 1
    later = saved(engine, "hour-later")
    with engine.begin() as connection:
        connection.execute(update(activity_events).where(activity_events.c.id == later["id"]).values(
            occurred_at=(datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()))
    assert store.enqueue(later["id"]) == 1


def test_new_device_never_receives_pre_registration_event(setup):
    engine, store, devices, _, _, clock = setup
    old = saved(engine, "old")
    clock.value = datetime.now(timezone.utc) + timedelta(seconds=1)
    devices.upsert("owner-a", subscription("new"))
    assert store.enqueue(old["id"]) == 1
    assert len(rows(engine)) == 1


def test_reactivated_device_does_not_receive_events_from_before_reactivation(setup):
    engine, store, devices, device, _, clock = setup
    old = saved(engine, "before-reactivation")
    clock.value = datetime.now(timezone.utc) + timedelta(seconds=1)
    devices.revoke("owner-a", device["endpoint"])
    devices.upsert("owner-a", device)
    assert store.enqueue(old["id"]) == 0


def test_scan_failure_is_quiet_but_needs_no_routine_opt_in(setup):
    engine, store, _, _, _, _ = setup
    issue = saved(engine, "failed-scan", kind="feed.scan", status="failed")
    assert store.enqueue(issue["id"]) == 1
    assert ALERTS["scan_issue"][2] is True


def test_newer_recovery_prevents_a_late_failure_alert(setup):
    engine, store, _, _, _, _ = setup
    delayed = saved(engine, "delayed-failure")
    saved(engine, "already-recovered", status="succeeded")
    assert store.enqueue(delayed["id"]) == 0


def test_sender_payload_is_fixed_code_and_event_number_only(setup):
    _, _, _, device, _, _ = setup
    calls = []
    sender = WebPushSender(enabled=True, private_key="fake", contact="mailto:test@example.test",
                           send=lambda **kwargs: calls.append(kwargs) or SimpleNamespace(status_code=201))
    assert sender.send_notification(device, code="sale", event_id=123).status == "accepted"
    assert json.loads(calls[0]["data"]) == {"version": 1, "code": "sale", "event_id": 123}
    assert calls[0]["ttl"] == 86400 and calls[0]["headers"] == {"Urgency": "high"}
    assert sender.send_notification(device, code="scan", event_id=124).status == "accepted"
    assert calls[1]["ttl"] == 3600 and calls[1]["headers"] == {"Urgency": "normal"}
    for code, event_id in (("https://evil.test", 1), ("sale", True), ("sale", -1)):
        with pytest.raises(ValueError):
            delivery_payload(code, event_id)
