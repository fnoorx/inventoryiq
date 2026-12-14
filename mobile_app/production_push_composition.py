"""Explicit, default-off composition for a future business Web Push owner.

No entry point calls this factory. Construction verifies a reviewed PostgreSQL
schema, app public key and current device registrations without starting a
dispatcher or contacting a push provider. A separately approved handoff must
still wire and start the returned runtime after the old owner has stopped.
"""

from __future__ import annotations

import hmac

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import text
from sqlalchemy.engine import Engine

from mobile_app.production_job_runtime import EXPECTED_REVISION
from mobile_app.production_push_runtime import PreparedProductionPushRuntime
from mobile_app.push_delivery import PushDeliveryStore
from mobile_app.push_subscriptions import PushConfig, PushSubscriptionStore, _owner
from mobile_app.web_push import WebPushSender, _decode_key, validate_endpoint


def _matching_vapid_pair(private_key, public_key):
    if not isinstance(private_key, str) or not 1 <= len(private_key) <= 8192:
        raise ValueError("Supply a reviewed VAPID key pair.")
    try:
        parsed = serialization.load_pem_private_key(private_key.encode("ascii"), password=None)
        if not isinstance(parsed, ec.EllipticCurvePrivateKey) or not isinstance(parsed.curve, ec.SECP256R1):
            raise ValueError
        actual = parsed.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        if not hmac.compare_digest(actual, _decode_key(public_key, 65)):
            raise ValueError
    except (ValueError, TypeError, UnicodeError):
        raise ValueError("Supply a reviewed VAPID key pair.") from None


def build_prepared_push_runtime(web_runtime, *, owner, approved_endpoints,
                                app_push_config: PushConfig, vapid_private_key,
                                contact, previous_dispatcher_stopped=False,
                                routine_enabled=False, send=None,
                                poll_seconds=1, max_backoff_seconds=30,
                                shutdown_timeout=5):
    """Bind one explicit owner and reviewed devices; never start or send.

    The dispatcher cancels any queued delivery outside the approved endpoint
    set. New device registrations need a new reviewed runtime construction.
    Per-device routine consent is still rechecked by the outbox when sending.
    """
    if previous_dispatcher_stopped is not True:
        raise ValueError("Confirm the previous push dispatcher stopped before handoff.")
    if type(routine_enabled) is not bool:
        raise ValueError("Routine delivery needs an explicit global choice.")
    owner = _owner(owner)
    if not isinstance(approved_endpoints, frozenset) or not approved_endpoints:
        raise ValueError("Supply a nonempty reviewed set of push devices.")
    endpoints = frozenset(validate_endpoint(value) for value in approved_endpoints)
    if not isinstance(app_push_config, PushConfig) or not app_push_config.enabled:
        raise ValueError("The app must expose the reviewed push public key.")
    _matching_vapid_pair(vapid_private_key, app_push_config.public_key)
    if send is not None and not callable(send):
        raise ValueError("Supply a callable push transport.")
    engine = getattr(web_runtime, "engine", None)
    if not isinstance(engine, Engine) or engine.dialect.name != "postgresql":
        raise ValueError("The business listener must share its PostgreSQL engine with push.")
    try:
        with engine.connect() as connection:
            versions = {row[0] for row in connection.execute(text("SELECT version_num FROM alembic_version"))}
        if versions != {EXPECTED_REVISION}:
            raise ValueError("The push database is not at the reviewed schema revision.")
        subscriptions = PushSubscriptionStore(engine)
        for endpoint in endpoints:
            if not subscriptions.preference(owner, endpoint)["subscribed"]:
                raise ValueError("A reviewed push device is not active for this owner.")
    except ValueError:
        raise
    except Exception:
        # SQL/driver exceptions can contain private connection details.
        raise RuntimeError("InventoryIQ could not verify the push schema and devices.") from None
    sender = WebPushSender(enabled=True, private_key=vapid_private_key,
                           contact=contact, send=send)
    outbox = PushDeliveryStore(engine, owner=owner, sender=sender, enabled=True,
                               routine_enabled=routine_enabled,
                               approved_endpoints=endpoints)
    return PreparedProductionPushRuntime(
        engine=engine, store=outbox, scope="production_prepared",
        previous_dispatcher_stopped=True, enabled=True,
        poll_seconds=poll_seconds, max_backoff_seconds=max_backoff_seconds,
        shutdown_timeout=shutdown_timeout,
    )
