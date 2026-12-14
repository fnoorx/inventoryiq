"""Opt-in Web Push transport; no configuration, database or sends at import time.

Subscription endpoints and keys are credentials: store them only server-side,
associate them with the authenticated operator, and never log them. Callers must
persist Activity before attempting delivery. An accepted push is not proof that
the device displayed it; Activity remains the durable source of truth.
"""

import base64
import binascii
import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric import ec


def validate_endpoint(value):
    """Allow browser push providers, never arbitrary client-supplied URLs."""
    try:
        if (not isinstance(value, str) or not 1 <= len(value) <= 2048
                or not value.isascii() or any(not 33 <= ord(char) <= 126 for char in value)
                or any(char in value for char in "\\?#")):
            raise ValueError
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        trusted = host in {"fcm.googleapis.com", "updates.push.services.mozilla.com"}
        # Apple documents *.push.apple.com; anchor the complete DNS suffix.
        trusted = trusted or bool(re.fullmatch(r"(?:[a-z0-9]+(?:-[a-z0-9]+)*\.)+push\.apple\.com", host))
        if (not trusted or parsed.scheme != "https" or parsed.username is not None
                or parsed.password is not None or parsed.port is not None
                or parsed.query or parsed.fragment or not parsed.path.startswith("/")
                or parsed.path == "/" or parsed.netloc != host):
            raise ValueError
        return value
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Use a supported browser HTTPS push subscription.") from None


def _decode_key(value, length):
    if (not isinstance(value, str) or len(value) > 100
            or not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", value)):
        raise ValueError("Invalid push subscription keys.")
    try:
        raw = base64.b64decode(value.rstrip("=") + "=" * (-len(value.rstrip("=")) % 4),
                               altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("Invalid push subscription keys.") from None
    if len(raw) != length:
        raise ValueError("Invalid push subscription keys.")
    return raw


def validate_subscription(value):
    """Return only bounded standard fields, dropping browser/provider metadata."""
    if not isinstance(value, dict) or not isinstance(value.get("keys"), dict):
        raise ValueError("Invalid push subscription.")
    endpoint = validate_endpoint(value.get("endpoint"))
    public = _decode_key(value["keys"].get("p256dh"), 65)
    auth = _decode_key(value["keys"].get("auth"), 16)
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), public)
    except ValueError:
        raise ValueError("Invalid push subscription keys.") from None
    encode = lambda raw: base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return {"endpoint": endpoint, "keys": {"p256dh": encode(public), "auth": encode(auth)}}


def action_payload():
    """Keep business details and identifiers off the lock screen/provider."""
    return {"title": "InventoryIQ", "body": "You have a new update. Open Activity to review.",
            "url": "/activity"}


@dataclass(frozen=True)
class PushResult:
    # accepted means the push service accepted it, not delivery to a device.
    status: str
    status_code: int | None = None


def pywebpush_send(**kwargs):
    """Lazy optional production adapter, with redirects and ambient auth off."""
    from pywebpush import webpush
    from requests import Session
    # The secret stores PEM; pywebpush needs DER base64 or a filename.
    # Convert in memory without creating a private-key temp file.
    key = kwargs.get("vapid_private_key")
    if isinstance(key, str) and key.startswith("-----BEGIN"):
        from cryptography.hazmat.primitives import serialization
        private = serialization.load_pem_private_key(key.encode("ascii"), password=None)
        encoded = private.private_bytes(serialization.Encoding.DER,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        kwargs["vapid_private_key"] = base64.urlsafe_b64encode(encoded).decode("ascii").rstrip("=")

    class PushSession(Session):
        def request(self, method, url, **options):
            validate_endpoint(url)
            options["allow_redirects"] = False
            return super().request(method, url, **options)

    with PushSession() as session:
        session.trust_env = False
        return webpush(**kwargs, requests_session=session, verbose=False)


class WebPushSender:
    """Explicitly enabled, injected sender; never retries ambiguous requests.

    Expired (404/410) subscriptions should be disabled by the subscription
    repository. Failures must not roll back the underlying Activity record.
    pywebpush is optional until this adapter is explicitly enabled.
    """

    def __init__(self, *, enabled=False, private_key=None, contact=None, send=None):
        if type(enabled) is not bool:
            raise ValueError("Push enablement must be an explicit boolean.")
        if enabled and (not isinstance(private_key, str) or not private_key.strip()
                        or not isinstance(contact, str)
                        or not re.fullmatch(r"mailto:[^\s@]+@[^\s@]+\.[^\s@]+", contact)):
            raise ValueError("Enabled Web Push requires a VAPID private key and mailto contact.")
        self.enabled = enabled
        self._private_key = private_key
        self._contact = contact
        self._send = send if send is not None else pywebpush_send

    def send_action(self, subscription):
        return self._deliver(subscription, action_payload())

    def send_notification(self, subscription, *, code, event_id):
        from mobile_app.notification_policy import delivery_payload
        return self._deliver(subscription, delivery_payload(code, event_id))

    def _deliver(self, subscription, payload):
        if not self.enabled:
            return PushResult("disabled")
        subscription = validate_subscription(subscription)
        delivery_options = {"ttl": 300}
        if payload.get("version") == 1:
            from mobile_app.notification_policy import ALERTS
            quiet = ALERTS[payload["code"]][2]
            delivery_options = {"ttl": 3600 if quiet else 86400,
                                "headers": {"Urgency": "normal" if quiet else "high"}}
        raised = False
        try:
            response = self._send(subscription_info=subscription,
                                  data=json.dumps(payload, separators=(",", ":")),
                                  vapid_private_key=self._private_key,
                                  vapid_claims={"sub": self._contact},
                                  timeout=5, content_encoding="aes128gcm", **delivery_options)
            status = getattr(response, "status_code", None)
        except Exception as error:
            raised = True
            # Provider exceptions can embed endpoint credentials and raw bodies.
            # Do not log or return them. Keep Response truthiness out of this:
            # requests treats 404/410 responses as false.
            status = getattr(getattr(error, "response", None), "status_code", None)
        if type(status) is not int or not 100 <= status <= 599:
            # No trustworthy provider response means the request may have
            # reached the push service. The outbox must not replay it.
            return PushResult("unknown")
        if status in {404, 410}:
            return PushResult("expired", status)
        if 200 <= status < 300 and not raised:
            return PushResult("accepted", status)
        if 400 <= status < 500 and status != 408:
            # 429 is a definite rejection and the outbox alone may retry it.
            return PushResult("failed", status)
        # Redirects are disabled; timeouts, 5xx and other replies may have
        # accepted the notification before reporting an error.
        return PushResult("unknown", status)
