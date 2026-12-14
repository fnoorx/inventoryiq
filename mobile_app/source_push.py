"""Optional shared source-history Activity and push-intent composition.

The normal business factory does not call this helper. It never sends a push.
History, Activity and per-device delivery intents commit in one transaction;
stored routine consent is checked when enqueuing and again at dispatch.
"""

from mobile_app.push_delivery import PushDeliveryStore, enqueue_activity_push
from mobile_app.push_subscriptions import _owner
from mobile_app.source_activity import record_source_outcome
from mobile_app.source_history import PostgresSourceHistory
from services.activity_events import record_activity


def prepared_shared_source_history_with_push(engine, *, owner, outbox):
    """Bind an explicit owner and reviewed-device outbox without starting work."""
    owner = _owner(owner)
    if (not isinstance(outbox, PushDeliveryStore) or outbox.engine is not engine
            or outbox.owner != owner or not outbox.enabled
            or not outbox.approved_subscription_ids
            or not callable(getattr(outbox.sender, "send_action", None))):
        raise ValueError("Supply an enabled owner-bound outbox with reviewed push devices.")
    # Freeze the reviewed scope. Mutating an outbox object later must not turn
    # a routine-disabled history into a new notification producer.
    routine_enabled = outbox.routine_enabled
    approved_ids = outbox.approved_subscription_ids
    now = outbox.now

    def record_and_enqueue(connection, record, sanitized_result):
        event = record_source_outcome(connection, record, sanitized_result)
        try:
            # The scan outcome is primary. Keep an optional push-insert failure
            # inside a savepoint so it cannot erase the saved result or event.
            with connection.begin_nested():
                enqueue_activity_push(connection, event_id=event["id"], owner=owner,
                                      now=now(), routine_enabled=routine_enabled,
                                      approved_subscription_ids=approved_ids)
        except Exception:
            record_activity(
                connection, event_key=f"push-enqueue:{event['id']}",
                kind="notification", status="needs_review", severity="warning",
                title="Device alert needs review",
                summary="A device alert could not be queued. The saved scan result is available in Research.",
                action_url="/research",
            )

    return PostgresSourceHistory(engine, scope="shared_backend",
                                 activity_recorder=record_and_enqueue)
