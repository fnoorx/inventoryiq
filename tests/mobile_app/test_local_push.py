import base64
import json
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from flask import Flask, session
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import create_engine, select

from mobile_app.local_push import LocalPreviewPush
from mobile_app.server import create_app
from mobile_app.push_subscriptions import PushConflict
from services.database_tables import activity_events, metadata, push_deliveries


@pytest.fixture
def local(tmp_path):
    directory = tmp_path / ".local"
    directory.mkdir()
    database = directory / "phone-inventory.sqlite3"
    engine = create_engine(f"sqlite:///{database.as_posix()}")
    metadata.create_all(engine)
    calls = []
    options = dict(engine=engine, test_database_path=database, local_dir=directory,
                   enabled=True, contact="mailto:test@example.com",
                   send=lambda **kwargs: calls.append(kwargs) or SimpleNamespace(status_code=201))
    preview = LocalPreviewPush(**options)
    preview.bind_origin("https://first.trycloudflare.com")
    public = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    encode = lambda value: base64.urlsafe_b64encode(value).decode().rstrip("=")
    device = {"endpoint": "https://web.push.apple.com/local-device", "keys": {
        "p256dh": encode(public), "auth": encode(b"0123456789abcdef")}}
    yield preview, device, calls, options
    engine.dispose()


def test_key_reuse_and_origin_binding_never_send_or_initialize(local):
    preview, _, calls, options = local
    second = LocalPreviewPush(**options)
    second.bind_origin(preview.origin)
    assert second.config == preview.config and second.owner == preview.owner
    third = LocalPreviewPush(**options)
    third.bind_origin("https://second.trycloudflare.com")
    assert third.owner != preview.owner
    with pytest.raises(ValueError, match="Restart"):
        preview.bind_origin(third.origin)
    assert calls == []
    assert list(options["local_dir"].glob("*.pem")) == [options["local_dir"] / "preview-vapid-private.pem"]


def test_opt_in_and_isolated_path_are_required(local):
    _, _, _, options = local
    with pytest.raises(ValueError, match="opt-in"):
        LocalPreviewPush(**{**options, "enabled": False})
    with pytest.raises(ValueError, match="isolated"):
        LocalPreviewPush(**{**options, "test_database_path": options["local_dir"] / "business.sqlite3"})


def test_explicit_test_is_transactional_generic_and_idempotent(local):
    preview, device, calls, options = local
    request_id = str(uuid4())
    with pytest.raises(PushConflict):
        preview.test_alert(endpoint=device["endpoint"], request_id=request_id)
    preview.subscriptions.upsert(preview.owner, device)
    assert calls == []
    result = preview.test_alert(endpoint=device["endpoint"], request_id=request_id)
    assert result["status"] == "accepted"
    assert json.loads(calls[0]["data"]) == {"version": 1, "code": "generic", "event_id": 1}
    encoded = calls[0]["vapid_private_key"]
    parsed = serialization.load_der_private_key(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)), password=None)
    public = parsed.public_key().public_bytes(serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint)
    assert base64.urlsafe_b64encode(public).decode().rstrip("=") == preview.config.public_key
    assert preview.test_alert(endpoint=device["endpoint"], request_id=request_id)["status"] == "already_recorded"
    assert len(calls) == 1
    with options["engine"].connect() as connection:
        assert len(connection.execute(select(activity_events)).all()) == 1
        assert connection.execute(select(push_deliveries.c.state)).scalar_one() == "accepted"


def test_routine_consent_and_changed_origin_isolation(local):
    preview, device, calls, options = local
    preview.subscriptions.upsert(preview.owner, device)
    with pytest.raises(PushConflict):
        preview.test_alert(endpoint=device["endpoint"], request_id=str(uuid4()), routine=True)
    preview.subscriptions.set_routine(preview.owner, device["endpoint"], True)
    assert preview.test_alert(endpoint=device["endpoint"], request_id=str(uuid4()), routine=True)["status"] == "accepted"
    changed = LocalPreviewPush(**options)
    changed.bind_origin("https://second.trycloudflare.com")
    with pytest.raises(PushConflict):
        changed.test_alert(endpoint=device["endpoint"], request_id=str(uuid4()))
    assert len(calls) == 1


@pytest.mark.parametrize("secure,age,origin,site,allowed", [
    (True, 0, "https://first.trycloudflare.com", "same-origin", True),
    (False, 0, "https://first.trycloudflare.com", "same-origin", False),
    (True, 43201, "https://first.trycloudflare.com", "same-origin", False),
    (True, -5, "https://first.trycloudflare.com", "same-origin", False),
    (True, 0, "https://second.trycloudflare.com", "same-origin", False),
    (True, 0, None, "same-origin", False),
    (True, 0, "https://first.trycloudflare.com", "cross-site", False),
])
def test_current_password_session_and_exact_origin_gate(local, secure, age, origin, site, allowed):
    preview, _, _, _ = local
    app = Flask(__name__)
    app.secret_key = "synthetic"
    headers = {"X-Scan-Request": "1", "Sec-Fetch-Site": site}
    if origin:
        headers["Origin"] = origin
    with app.test_request_context("/api/push/test", base_url=("https" if secure else "http") + "://first.trycloudflare.com", headers=headers):
        session["authenticated_at"] = time.time() - age
        assert (preview.request_owner(writing=True) == preview.owner) is allowed


def test_explicit_test_never_drains_a_different_pending_device(local):
    preview, device, calls, options = local
    preview.subscriptions.upsert(preview.owner, device)
    other = {**device, "endpoint": "https://web.push.apple.com/other-device"}
    preview.subscriptions.upsert(preview.owner, other)
    from mobile_app.push_delivery import PushDeliveryStore
    from services.activity_events import ActivityStore
    earlier = ActivityStore(options["engine"]).record(event_key="pending-other", kind="test",
        status="failed", severity="error", title="Earlier", summary="Earlier")
    store = PushDeliveryStore(options["engine"], owner=preview.owner, sender=preview._sender, enabled=True,
                              approved_endpoints=frozenset({other["endpoint"]}))
    assert store.enqueue(earlier["id"]) == 1
    preview.test_alert(endpoint=device["endpoint"], request_id=str(uuid4()))
    assert len(calls) == 1 and calls[0]["subscription_info"]["endpoint"] == device["endpoint"]
    with options["engine"].connect() as connection:
        assert connection.execute(select(push_deliveries.c.state).where(
            push_deliveries.c.event_id == earlier["id"])).scalar_one() == "pending"


def test_protected_preview_route_sends_only_after_this_device_subscribes(local):
    preview, device, calls, _ = local
    app = create_app(trust_preview_proxy=True, push_config=preview.config,
                     push_store=preview.subscriptions, local_push=preview)
    app.secret_key = "synthetic-preview-session"
    client = app.test_client()
    base_url = "https://first.trycloudflare.com"
    with client.session_transaction(base_url=base_url) as saved:
        saved["authenticated_at"] = time.time()
    headers = {"X-Scan-Request": "1", "Origin": base_url,
               "X-Forwarded-Proto": "https"}
    config = client.get("/api/push/config", base_url=base_url,
                        headers={"X-Scan-Request": "1", "X-Forwarded-Proto": "https"})
    assert config.status_code == 200 and config.json["test_enabled"] is True
    blocked = client.post("/api/push/test", base_url=base_url, headers=headers,
        json={"endpoint": device["endpoint"], "request_id": str(uuid4()), "routine": False})
    assert blocked.status_code == 409 and calls == []
    assert client.post("/api/push/subscriptions", base_url=base_url, headers=headers,
                       json={"subscription": device}).status_code == 200
    sent = client.post("/api/push/test", base_url=base_url, headers=headers,
        json={"endpoint": device["endpoint"], "request_id": str(uuid4()), "routine": False})
    assert sent.status_code == 200 and sent.json["status"] == "accepted" and len(calls) == 1
    assert create_app().test_client().post("/api/push/test").status_code == 404


@pytest.mark.parametrize("origin", ["http://first.trycloudflare.com", "https://first.trycloudflare.com/",
    "https://user@first.trycloudflare.com", "https://first.trycloudflare.com:443",
    "https://first.trycloudflare.com?query=1", "https://first.trycloudflare.com/#fragment"])
def test_origin_binding_rejects_ambiguous_urls(local, origin):
    preview, _, _, _ = local
    with pytest.raises(ValueError, match="exact HTTPS"):
        preview.bind_origin(origin)
