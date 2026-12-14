"""Owner-bound device consent; construction never initializes/migrates a DB."""

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json

from sqlalchemy import inspect, select, update

from mobile_app.web_push import _decode_key, validate_endpoint, validate_subscription
from mobile_app.notification_policy import ALERTS, device_alert_enabled
from cryptography.hazmat.primitives.asymmetric import ec
from services.database_tables import push_subscriptions as subscriptions


class PushUnavailable(RuntimeError):
    pass


class PushConflict(ValueError):
    pass


@dataclass(frozen=True)
class PushConfig:
    enabled: bool = False
    public_key: str | None = None

    def __post_init__(self):
        if type(self.enabled) is not bool:
            raise ValueError("Push enablement must be an explicit boolean.")
        if self.enabled:
            try:
                ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), _decode_key(self.public_key, 65))
            except ValueError:
                raise ValueError("Enabled push requires a valid VAPID public key.") from None


def _owner(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 256
            or not value.isascii() or any(ord(char) < 33 or ord(char) > 126 for char in value)):
        raise ValueError("A verified business user is required.")
    return value


def category_overrides(value):
    if value is None:
        return {}
    choices = json.loads(value)
    if not isinstance(choices, dict) or any(
            code not in ALERTS or type(enabled) is not bool for code, enabled in choices.items()):
        raise ValueError("Invalid saved alert preferences.")
    return choices


class PushSubscriptionStore:
    def __init__(self, engine, *, now=lambda: datetime.now(timezone.utc)):
        self.engine, self.now = engine, now

    def _require_table(self, connection):
        inspector = inspect(connection)
        if (not inspector.has_table("push_subscriptions") or
                not {"routine_enabled", "category_preferences"} <=
                {column["name"] for column in inspector.get_columns("push_subscriptions")}):
            raise PushUnavailable("Device notifications have not been activated for this database.")

    def ready(self):
        with self.engine.connect() as connection:
            self._require_table(connection)

    def upsert(self, owner, subscription):
        owner = _owner(owner)
        clean = validate_subscription(subscription)
        identity = hashlib.sha256(clean["endpoint"].encode()).hexdigest()
        timestamp = self.now().isoformat()
        with self.engine.begin() as connection:
            self._require_table(connection)
            if connection.dialect.name == "sqlite":
                from sqlalchemy.dialects.sqlite import insert
            elif connection.dialect.name == "postgresql":
                from sqlalchemy.dialects.postgresql import insert
            else:
                raise PushUnavailable("Push subscriptions require SQLite or PostgreSQL.")
            # The unique endpoint prevents cross-account takeover even on races.
            connection.execute(insert(subscriptions).values(
                id=identity, endpoint=clean["endpoint"], owner=owner,
                p256dh=clean["keys"]["p256dh"], auth=clean["keys"]["auth"], active=True,
                routine_enabled=False,
                created_at=timestamp, updated_at=timestamp,
            ).on_conflict_do_nothing(index_elements=[subscriptions.c.id]))
            row = connection.execute(select(subscriptions).where(subscriptions.c.id == identity)
                                     .with_for_update()).mappings().one()
            if row["owner"] != owner or row["endpoint"] != clean["endpoint"]:
                raise PushConflict("This device subscription cannot be registered to this account.")
            if (not row["active"] or row["p256dh"] != clean["keys"]["p256dh"]
                    or row["auth"] != clean["keys"]["auth"]):
                connection.execute(update(subscriptions).where(subscriptions.c.id == identity,
                    subscriptions.c.owner == owner).values(active=True, routine_enabled=False, category_preferences=None,
                                                            updated_at=timestamp, **clean["keys"]))
        return {"subscribed": True}

    def revoke(self, owner, endpoint):
        owner, endpoint = _owner(owner), validate_endpoint(endpoint)
        with self.engine.begin() as connection:
            self._require_table(connection)
            # Idempotent and opaque: another owner's row is neither changed nor disclosed.
            connection.execute(update(subscriptions).where(subscriptions.c.owner == owner,
                subscriptions.c.endpoint == endpoint, subscriptions.c.active.is_(True))
                .values(active=False, routine_enabled=False, category_preferences=None, updated_at=self.now().isoformat()))
        return {"subscribed": False}

    def preference(self, owner, endpoint):
        """Return only this active device's choices, without its push keys."""
        owner, endpoint = _owner(owner), validate_endpoint(endpoint)
        with self.engine.connect() as connection:
            self._require_table(connection)
            row = connection.execute(select(subscriptions.c.routine_enabled).where(
                subscriptions.c.owner == owner, subscriptions.c.endpoint == endpoint,
                subscriptions.c.active.is_(True))).first()
        return {"subscribed": row is not None,
                "routine_enabled": bool(row.routine_enabled) if row else False}

    def set_routine(self, owner, endpoint, enabled):
        """Opt one registered device in or out; another owner cannot use it."""
        owner, endpoint = _owner(owner), validate_endpoint(endpoint)
        if type(enabled) is not bool:
            raise ValueError("Choose whether this device receives routine alerts.")
        with self.engine.begin() as connection:
            self._require_table(connection)
            row = connection.execute(select(subscriptions.c.id, subscriptions.c.routine_enabled).where(
                subscriptions.c.owner == owner, subscriptions.c.endpoint == endpoint,
                subscriptions.c.active.is_(True)).with_for_update()).first()
            if row is None:
                raise PushConflict("This device is not registered to this account.")
            if row.routine_enabled != enabled:
                # Keep key/consent version unchanged for pending actionable
                # alerts; the routine flag is rechecked at dispatch.
                connection.execute(update(subscriptions).where(
                    subscriptions.c.id == row.id, subscriptions.c.owner == owner,
                    subscriptions.c.active.is_(True)).values(routine_enabled=enabled))
        return {"subscribed": True, "routine_enabled": enabled}

    def categories(self, owner, endpoint, *, change=None):
        owner, endpoint = _owner(owner), validate_endpoint(endpoint)
        if change is not None and (not isinstance(change[0], str) or change[0] not in ALERTS
                                   or type(change[1]) is not bool):
            raise ValueError("Choose a notification type and whether to enable it.")
        with self.engine.begin() as connection:
            self._require_table(connection)
            target = (subscriptions.c.owner == owner, subscriptions.c.endpoint == endpoint,
                      subscriptions.c.active.is_(True))
            query = select(subscriptions.c.routine_enabled, subscriptions.c.category_preferences).where(*target)
            row = connection.execute(query if change is None else query.with_for_update()).first()
            if row is None:
                if change is not None:
                    raise PushConflict("This device is not registered to this account.")
                return {"subscribed": False, "categories": {}}
            overrides = category_overrides(row.category_preferences)
            if change is not None:
                code, enabled = change
                overrides[code] = enabled
                connection.execute(update(subscriptions).where(*target)
                                   .values(category_preferences=json.dumps(overrides, sort_keys=True)))
            return {"subscribed": True, "categories": {
                code: device_alert_enabled(code, row.routine_enabled, overrides) for code in ALERTS}}

    def active_for(self, owner):
        """Internal delivery input only; never serialize these credentials to an API."""
        owner = _owner(owner)
        with self.engine.connect() as connection:
            self._require_table(connection)
            rows = connection.execute(select(subscriptions).where(subscriptions.c.owner == owner,
                subscriptions.c.active.is_(True))).mappings().all()
        return [{"endpoint": row["endpoint"], "keys": {"p256dh": row["p256dh"], "auth": row["auth"]}}
                for row in rows]
