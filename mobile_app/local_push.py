"""Opt-in HTTPS preview alerts, bound only to its isolated SQLite database.

Construction never initializes a database or sends. There is no background
worker: only an explicit test action records Activity and invokes the existing
outbox dispatcher. Keys stay in the caller's ignored .local directory.
"""

import base64
import hashlib
import importlib.util
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy.engine import Engine

from mobile_app.preview_auth import SESSION_SECONDS
from mobile_app.push_delivery import PushDeliveryStore, enqueue_activity_push
from mobile_app.push_subscriptions import PushConfig, PushConflict, PushSubscriptionStore
from mobile_app.web_push import WebPushSender, validate_endpoint
from services.activity_events import record_activity


def _key_pair(local_dir):
    target = local_dir / "preview-vapid-private.pem"
    if not target.exists():
        private = ec.generate_private_key(ec.SECP256R1())
        encoded = private.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        # Exclusive creation avoids overwriting an existing device identity.
        with target.open("xb") as output:
            output.write(encoded)
        target.chmod(0o600)
    try:
        encoded = target.read_bytes()
        private = serialization.load_pem_private_key(encoded, password=None)
        if not isinstance(private, ec.EllipticCurvePrivateKey) or not isinstance(private.curve, ec.SECP256R1):
            raise ValueError
        public = private.public_key().public_bytes(serialization.Encoding.X962,
                                                   serialization.PublicFormat.UncompressedPoint)
        # pywebpush accepts base64 DER text or a PEM file path, not PEM text.
        # Keep the persisted key in PEM for inspection and pass DER in memory.
        der = private.private_bytes(serialization.Encoding.DER,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        return base64.urlsafe_b64encode(der).decode("ascii").rstrip("="), base64.urlsafe_b64encode(public).decode("ascii").rstrip("=")
    except (ValueError, TypeError, UnicodeError, OSError):
        raise ValueError("Local preview notification key is unavailable; preserve it for review.") from None


def _origin(value):
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment or parsed.port
                or parsed.netloc != parsed.hostname or not value.isascii()):
            raise ValueError
        return value
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Bind local notifications to the exact HTTPS preview origin.") from None


class LocalPreviewPush:
    def __init__(self, *, engine, test_database_path, local_dir, contact,
                 enabled=False, send=None):
        if enabled is not True:
            raise ValueError("Local device notifications require explicit opt-in.")
        if send is None and importlib.util.find_spec("pywebpush") is None:
            raise RuntimeError("Install mobile_app/requirements-push.txt before enabling local alerts.")
        local_dir = Path(local_dir).resolve()
        database_path = Path(test_database_path).resolve()
        if (local_dir.name != ".local" or database_path != local_dir / "phone-inventory.sqlite3"
                or not isinstance(engine, Engine) or engine.dialect.name != "sqlite"
                or not engine.url.database or Path(engine.url.database).resolve() != database_path
                or not database_path.is_file()):
            raise ValueError("Local notifications require the existing isolated phone SQLite database.")
        self.subscriptions = PushSubscriptionStore(engine)
        self.subscriptions.ready()  # Never migrate or initialize on this path.
        private, public = _key_pair(local_dir)
        self.config = PushConfig(enabled=True, public_key=public)
        self._sender = WebPushSender(enabled=True, private_key=private, contact=contact, send=send)
        self._engine = engine
        self._lock = threading.Lock()
        self.origin = None
        self.owner = None

    def bind_origin(self, origin):
        """Launcher calls once after Cloudflare supplies its exact public URL."""
        origin = _origin(origin)
        if self.origin is not None and self.origin != origin:
            raise ValueError("Restart the preview before changing its notification origin.")
        self.origin = origin
        # Stable across a restart of the same origin/key, separate for every
        # quick-tunnel origin. Old subscriptions never become a new audience.
        self.owner = "local-preview:" + hashlib.sha256(
            (origin + "\n" + self.config.public_key).encode("ascii")).hexdigest()

    def request_owner(self, *, writing=False):
        """Current password session + HTTPS + exact origin, never cookie identity."""
        from flask import request, session
        authenticated_at = session.get("authenticated_at")
        if (self.origin is None or not request.is_secure
                or request.host_url.rstrip("/") != self.origin
                or type(authenticated_at) not in (int, float)
                or not 0 <= time.time() - authenticated_at < SESSION_SECONDS):
            return None
        supplied = request.headers.get("Origin")
        if (request.headers.get("X-Scan-Request") != "1"
                or request.headers.get("Sec-Fetch-Site") == "cross-site"
                or (writing and supplied != self.origin)
                or (supplied is not None and supplied != self.origin)):
            return None
        return self.owner

    def test_alert(self, *, endpoint, request_id, routine=False):
        """One explicit device test; caller must first enforce request_owner(True).

        A retry with the same request UUID cannot create or replay an alert.
        Routine tests additionally require that device's separate routine consent.
        No endpoint, key, provider response or business detail is returned.
        """
        if self.owner is None:
            raise ValueError("Local notification origin has not been bound.")
        endpoint = validate_endpoint(endpoint)
        if type(routine) is not bool:
            raise ValueError("Choose an actionable or routine test alert.")
        try:
            request_id = str(UUID(request_id))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Supply a new test request UUID.") from None
        with self._lock:
            preference = self.subscriptions.categories(self.owner, endpoint)
            if not preference["categories"].get("routine" if routine else "generic"):
                raise PushConflict("Enable this device's alert consent before testing it.")
            outbox = PushDeliveryStore(self._engine, owner=self.owner, sender=self._sender,
                enabled=True, routine_enabled=True, approved_endpoints=frozenset({endpoint}))
            with self._engine.begin() as connection:
                event = record_activity(connection,
                    event_key=f"{self.owner}:test:{request_id}", kind="local.push_test",
                    status="completed" if routine else "needs_review", severity="info",
                    title="Local device alert test", summary="An explicit device alert test was requested.",
                    action_url="/activity")
                added = enqueue_activity_push(connection, event_id=event["id"], owner=self.owner,
                    routine_enabled=True, approved_subscription_ids=outbox.approved_subscription_ids)
            if not added:
                return {"status": "already_recorded", "event_id": event["id"]}
            return {"status": outbox.dispatch_one(event_id=event["id"],
                subscription_id=hashlib.sha256(endpoint.encode()).hexdigest()), "event_id": event["id"]}
