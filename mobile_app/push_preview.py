"""Explicit SQLite preview composition. This sender never contacts a provider."""

from threading import Lock

from sqlalchemy.engine import Engine

from mobile_app.push_delivery import PushDeliveryStore
from mobile_app.push_runtime import IsolatedPushRuntime
from mobile_app.push_subscriptions import PushConfig, PushSubscriptionStore
from mobile_app.web_push import PushResult


class PreviewPushSender:
    """Count simulated provider acceptances without retaining device capabilities.

    A simulated acceptance does not produce an OS notification or prove delivery.
    Activity and the durable outbox remain available for recovery inspection.
    """

    def __init__(self):
        self._lock = Lock()
        self._accepted = 0

    @property
    def accepted_count(self):
        with self._lock:
            return self._accepted

    def send_action(self, subscription):
        with self._lock:
            self._accepted += 1
        return PushResult("accepted", 201)


def build_preview_push_runtime(*, engine, owner, approved_endpoints, push_config,
                               owner_lock_path, previous_owner_stopped=False,
                               routine_enabled=False, **runtime_options):
    """Prepare an already initialized isolated DB; never register, start or send.

    Public configuration is supplied explicitly so the app and browser use the
    same public key. No private key, environment credentials or transport exists
    in this composition. Only currently consenting reviewed devices qualify.
    """
    if not isinstance(engine, Engine) or engine.dialect.name != "sqlite":
        raise ValueError("Preview push requires an explicitly isolated SQLite engine.")
    if not isinstance(push_config, PushConfig) or not push_config.enabled:
        raise ValueError("Supply the preview app's explicit public push configuration.")
    if not isinstance(approved_endpoints, frozenset) or not approved_endpoints:
        raise ValueError("Supply a nonempty reviewed set of preview devices.")
    sender = PreviewPushSender()
    outbox = PushDeliveryStore(engine, owner=owner, sender=sender, enabled=True,
                               routine_enabled=routine_enabled,
                               approved_endpoints=approved_endpoints)
    subscriptions = PushSubscriptionStore(engine)
    for endpoint in approved_endpoints:
        if not subscriptions.preference(owner, endpoint)["subscribed"]:
            raise ValueError("A reviewed preview device is not active for this owner.")
    return IsolatedPushRuntime(store=outbox, owner_lock_path=owner_lock_path,
                               scope="isolated_test", enabled=True,
                               previous_owner_stopped=previous_owner_stopped,
                               **runtime_options)
