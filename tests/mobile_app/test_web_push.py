"""Push transport checks use synthetic keys and fake senders only."""

import base64
import json
import sys
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from mobile_app.web_push import WebPushSender, pywebpush_send, validate_subscription


@pytest.fixture
def subscription():
    public = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    encode = lambda raw: base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return {"endpoint": "https://web.push.apple.com/subscription-token",
            "keys": {"p256dh": encode(public), "auth": encode(b"0123456789abcdef")}}


@pytest.mark.parametrize("endpoint", [
    "https://web.push.apple.com/token", "https://regional.web.push.apple.com/token",
    "https://fcm.googleapis.com/fcm/send/token", "https://updates.push.services.mozilla.com/wpush/v2/token",
])
def test_supported_providers_and_extra_fields_removed(subscription, endpoint):
    subscription.update(endpoint=endpoint, expirationTime=None, operator="untrusted")
    subscription["keys"]["secret"] = "untrusted"
    clean = validate_subscription(subscription)
    assert set(clean) == {"endpoint", "keys"}
    assert set(clean["keys"]) == {"p256dh", "auth"}
    assert clean["endpoint"] == endpoint


@pytest.mark.parametrize("endpoint", [
    None, 10, "http://web.push.apple.com/token", "https://127.0.0.1/token",
    "https://169.254.169.254/latest/meta-data", "https://web.push.apple.com.evil.test/token",
    "https://evilpush.apple.com/token", "https://push.apple.com/token",
    "https://web.push.apple.com@evil.test/token", "https://user@web.push.apple.com/token",
    "https://web.push.apple.com:443/token", "https://web.push.apple.com:bad/token",
    "https://web.push.apple.com/token?target=http://localhost", "https://web.push.apple.com/token#part",
    "https://web.push.apple.com/", "https://web.push.apple.com", "https://web.push.apple.com./token",
    "https://web.push.apple.com\\@evil.test/token", "https://web.push.apple.com/to\nken",
    " https://web.push.apple.com/token", "https://web.push.apple.com/" + "x" * 2048,
])
def test_unsafe_endpoints_fail_without_network(subscription, endpoint):
    subscription["endpoint"] = endpoint
    with pytest.raises(ValueError, match="supported browser"):
        validate_subscription(subscription)


@pytest.mark.parametrize("key,value", [
    ("auth", None), ("auth", ""), ("auth", "x" * 200), ("auth", "!!!!"),
    ("auth", base64.urlsafe_b64encode(b"too short").decode()),
    ("p256dh", base64.urlsafe_b64encode(b"\x04" + b"\x00" * 64).decode()),
    ("p256dh", base64.urlsafe_b64encode(b"\x03" + b"\x00" * 64).decode()),
])
def test_invalid_key_material_rejected(subscription, key, value):
    subscription["keys"][key] = value
    with pytest.raises(ValueError, match="keys"):
        validate_subscription(subscription)


def test_disabled_sender_never_validates_or_sends():
    def forbidden(**kwargs):
        pytest.fail("Disabled sender made a send attempt")
    sender = WebPushSender(send=forbidden)
    assert sender.send_action(None).status == "disabled"
    assert "private" not in repr(sender)


@pytest.mark.parametrize("kwargs", [
    {"enabled": "true"}, {"enabled": True},
    {"enabled": True, "private_key": "secret", "contact": "https://localhost"},
    {"enabled": True, "private_key": "secret", "contact": "mailto:name@example.com\n"},
])
def test_configuration_fails_closed(kwargs):
    with pytest.raises(ValueError):
        WebPushSender(**kwargs)


def sender(send):
    return WebPushSender(enabled=True, private_key="synthetic-key",
                         contact="mailto:operator@example.com", send=send)


def test_only_generic_payload_and_bounded_options_sent(subscription):
    calls = []
    def send(**kwargs):
        calls.append(kwargs)
        kwargs["vapid_claims"]["aud"] = "mutated-by-library"
        return SimpleNamespace(status_code=201)
    push = sender(send)
    assert push.send_action(subscription).status == "accepted"
    assert push.send_action(subscription).status == "accepted"
    call = calls[0]
    assert call["timeout"] == 5
    assert call["ttl"] == 300
    assert call["content_encoding"] == "aes128gcm"
    assert call["vapid_claims"] is not calls[1]["vapid_claims"]
    payload = json.loads(call["data"])
    assert payload == {"title": "InventoryIQ", "body": "You have a new update. Open Activity to review.",
                       "url": "/activity"}
    assert call["subscription_info"] == subscription


def test_pem_secret_converts_to_der_in_memory_for_pywebpush(monkeypatch, subscription):
    private = ec.generate_private_key(ec.SECP256R1())
    pem = private.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    calls = []
    monkeypatch.setitem(sys.modules, "pywebpush", SimpleNamespace(
        webpush=lambda **kwargs: calls.append(kwargs) or SimpleNamespace(status_code=201)))
    pywebpush_send(subscription_info=subscription, vapid_private_key=pem)
    encoded = calls[0]["vapid_private_key"]
    assert "BEGIN" not in encoded
    der = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    restored = serialization.load_der_private_key(der, password=None)
    assert restored.private_numbers() == private.private_numbers()


def test_real_webpush_library_encrypts_with_the_pem_secret_without_network(monkeypatch, subscription):
    pytest.importorskip("pywebpush")
    private = ec.generate_private_key(ec.SECP256R1())
    pem = private.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    calls = []
    def transport(session, method, url, **options):
        calls.append((method, url, options))
        return SimpleNamespace(status_code=201, text="", headers={})
    monkeypatch.setattr("requests.Session.request", transport)
    # Exercise the real adapter directly too, so library/encoding errors
    # cannot be hidden by the sender's deliberately sanitized failure result.
    response = pywebpush_send(subscription_info=subscription, data='{"version":1,"code":"sale","event_id":1}',
        vapid_private_key=pem, vapid_claims={"sub": "mailto:test@example.test"}, ttl=86400,
        headers={"Urgency": "high"}, timeout=5, content_encoding="aes128gcm")
    assert response.status_code == 201
    push = WebPushSender(enabled=True, private_key=pem, contact="mailto:test@example.test")
    assert push.send_notification(subscription, code="sale", event_id=1).status == "accepted"
    method, url, options = calls[-1]
    assert method.lower() == "post" and url == subscription["endpoint"]
    assert isinstance(options["data"], bytes) and b'"sale"' not in options["data"]
    assert options["headers"]["Urgency"] == "high"
    assert options["allow_redirects"] is False


@pytest.mark.parametrize("status,expected", [(200, "accepted"), (202, "accepted"), (204, "accepted"),
    (301, "unknown"), (400, "failed"), (401, "failed"), (404, "expired"), (410, "expired"),
    (408, "unknown"), (429, "failed"), (503, "unknown"), (None, "unknown")])
def test_provider_outcomes_and_no_retries(subscription, status, expected):
    calls = []
    def send(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(status_code=status)
    result = sender(send).send_action(subscription)
    assert result.status == expected
    assert len(calls) == 1


def test_provider_exception_is_sanitized_and_expiry_detected(subscription, caplog):
    class FailedResponse:
        status_code = 410
        def __bool__(self):
            return False
    class ProviderError(Exception):
        response = FailedResponse()
    def fail(**kwargs):
        raise ProviderError("SECRET_ENDPOINT_TOKEN and raw provider body")
    result = sender(fail).send_action(subscription)
    assert result.status == "expired"
    assert "SECRET" not in repr(result) + caplog.text
    def timeout(**kwargs):
        raise TimeoutError("SECRET_ENDPOINT_TOKEN")
    assert sender(timeout).send_action(subscription).status == "unknown"


def test_untrusted_response_code_cannot_become_acceptance(subscription):
    for code in (True, "201", 99, 600):
        result = sender(lambda **kwargs: SimpleNamespace(status_code=code)).send_action(subscription)
        assert result.status == "unknown"
        assert result.status_code is None


def test_exception_with_success_code_is_still_uncertain(subscription):
    class ProviderError(Exception):
        response = SimpleNamespace(status_code=201)
    def fail(**kwargs):
        raise ProviderError("private provider body")
    assert sender(fail).send_action(subscription).status == "unknown"


def test_real_adapter_disables_redirects_and_ambient_credentials(monkeypatch, subscription):
    calls = []
    def request(session, method, url, **kwargs):
        calls.append((session, method, url, kwargs))
        assert session.trust_env is False
        return SimpleNamespace(status_code=201)
    def webpush(**kwargs):
        assert kwargs["verbose"] is False
        return kwargs["requests_session"].post(kwargs["subscription_info"]["endpoint"],
                                               timeout=kwargs["timeout"], allow_redirects=True)
    monkeypatch.setitem(sys.modules, "pywebpush", SimpleNamespace(webpush=webpush))
    monkeypatch.setattr("requests.Session.request", request)
    result = pywebpush_send(subscription_info=subscription, timeout=5)
    assert result.status_code == 201
    assert calls[0][3]["allow_redirects"] is False
    assert calls[0][3]["timeout"] == 5
