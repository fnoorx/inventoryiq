"""Production alert wiring for the standalone app (off unless configured).

Settings (all required when INVENTORYIQ_PUSH_ENABLED=1):
- INVENTORYIQ_PUSH_SCOPE=production_prepared
- INVENTORYIQ_PUSH_PUBLIC_KEY: the VAPID public key (base64url) shown to devices
- INVENTORYIQ_PUSH_SECRET_ARN: Secrets Manager JSON {"vapid_private_key": "<PEM>"}
- INVENTORYIQ_PUSH_CONTACT: mailto: contact sent to the push service

The dispatcher resolves active registrations on each cycle, including devices
added after startup. The private key is read from Secrets Manager in memory.
"""
from __future__ import annotations

import logging
import os

from sqlalchemy import select

LOG = logging.getLogger(__name__)


def configured_push_config():
    """The app's public alert settings, or None when alerts are off."""
    from mobile_app.push_subscriptions import PushConfig
    enabled = os.getenv("INVENTORYIQ_PUSH_ENABLED", "0")
    if enabled == "0":
        return None
    if enabled != "1" or os.getenv("INVENTORYIQ_PUSH_SCOPE") != "production_prepared":
        raise ValueError("Set INVENTORYIQ_PUSH_ENABLED=1 with INVENTORYIQ_PUSH_SCOPE=production_prepared.")
    return PushConfig(enabled=True, public_key=os.getenv("INVENTORYIQ_PUSH_PUBLIC_KEY", "").strip())


def approved_devices(engine):
    """(owner, endpoints) for the one owner with active devices, else (None, empty)."""
    from services.database_tables import push_subscriptions
    with engine.connect() as connection:
        rows = connection.execute(select(push_subscriptions.c.owner, push_subscriptions.c.endpoint).where(
            push_subscriptions.c.active.is_(True))).all()
    owners = {row.owner for row in rows}
    if len(owners) != 1:
        if len(owners) > 1:
            LOG.warning("Alerts not started: devices belong to more than one owner.")
        return None, frozenset()
    return owners.pop(), frozenset(row.endpoint for row in rows)


def push_runtime_factory(config, *, read_secret=None):
    """Factory for runner.run: build the dynamic dispatcher without starting it."""
    contact = os.getenv("INVENTORYIQ_PUSH_CONTACT", "").strip()
    secret_id = os.getenv("INVENTORYIQ_PUSH_SECRET_ARN", "").strip()
    if not contact.startswith("mailto:") or not secret_id:
        raise ValueError("Alerts need INVENTORYIQ_PUSH_CONTACT (mailto:) and INVENTORYIQ_PUSH_SECRET_ARN.")

    def create(runtime):
        import json
        from mobile_app.production_push_composition import _matching_vapid_pair
        from mobile_app.registered_push_runtime import RegisteredDevicePushRuntime
        from mobile_app.web_push import WebPushSender
        from mobile_app.push_subscriptions import PushConfig
        if not isinstance(config, PushConfig) or not config.enabled:
            raise ValueError("The app must expose the reviewed push public key.")
        reader = read_secret
        if reader is None:
            from services.credentials import _read_secret as reader
        secret = reader(secret_id)
        secret = json.loads(secret) if isinstance(secret, str) else secret
        if not isinstance(secret, dict) or set(secret) != {"vapid_private_key"}:
            raise ValueError("The alert secret must contain only vapid_private_key.")
        _matching_vapid_pair(secret["vapid_private_key"], config.public_key)
        sender = WebPushSender(enabled=True, private_key=secret["vapid_private_key"], contact=contact)
        return RegisteredDevicePushRuntime(engine=runtime.engine, sender=sender,
                                           previous_dispatcher_stopped=True)

    return create
