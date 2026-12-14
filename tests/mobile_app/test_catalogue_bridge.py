import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select

from mobile_app.catalogue_bridge import (
    CatalogueBridgeError, CatalogueWorker, IsolatedCatalogueBridge, encode, parse_request, parse_result,
    queue_urls, request_message,
)
from mobile_app.business_auth import protect_business
from mobile_app.server import create_app
from services.database_tables import activity_events, metadata


REQUEST = "https://sqs.ca-central-1.amazonaws.com/123456789012/catalogue-requests"
RESULT = "https://sqs.ca-central-1.amazonaws.com/123456789012/catalogue-results"
ORIGIN = "https://inventory.example.test"


class FakeQueues:
    def __init__(self):
        self.messages = {REQUEST: [], RESULT: []}
        self.sent = []

    def send_message(self, *, QueueUrl, MessageBody):
        self.sent.append((QueueUrl, MessageBody))
        self.messages[QueueUrl].append({"Body": MessageBody, "ReceiptHandle": str(uuid4())})

    def receive_message(self, *, QueueUrl, **_options):
        messages = self.messages[QueueUrl]
        return {"Messages": messages[:1]} if messages else {}

    def delete_message(self, *, QueueUrl, ReceiptHandle):
        self.messages[QueueUrl] = [row for row in self.messages[QueueUrl]
                                   if row["ReceiptHandle"] != ReceiptHandle]


@pytest.fixture
def bridge_parts(tmp_path):
    path = tmp_path / "isolated-catalogue.sqlite3"
    engine = create_engine(f"sqlite:///{path}")
    metadata.create_all(engine, tables=[activity_events])
    queue = FakeQueues()
    bridge = IsolatedCatalogueBridge(
        engine=engine, scope="isolated_test", test_database_path=path,
        client=queue, request_url=REQUEST, result_url=RESULT,
    )
    directory = tmp_path / "feed"
    directory.mkdir()
    saved_at = "2026-11-15T10:00:00"
    (directory / "catalogue_snapshot.json").write_text(json.dumps({
        "saved_at": saved_at,
        "products": {"shoe": {"product": "Sample shoe", "style_codes": ["STYLE-1"],
                              "price": "CAD $100.00", "link": "https://ca.feed.store.example.test/shoe"}},
    }), encoding="utf-8")
    (directory / "new_products.json").write_text(json.dumps({
        "saved_at": saved_at, "new_products": {}, "price_changes": [],
    }), encoding="utf-8")
    yield bridge, queue, directory, engine, path
    engine.dispose()


def _events(engine):
    with engine.connect() as connection:
        return connection.execute(select(activity_events).order_by(activity_events.c.id)).mappings().all()


def test_durable_worker_restart_after_lost_ack_never_repeats_check(bridge_parts, tmp_path):
    from mobile_app.catalogue_journal import CatalogueJournal

    bridge, queue, directory, engine, _ = bridge_parts
    request_id = uuid4().hex
    bridge.submit(owner="approved-user", request_id=request_id, style_code="STYLE-1", discount_percent="0")
    original = dict(queue.messages[REQUEST][0])
    calls = []

    def worker():
        return CatalogueWorker(client=queue, request_url=REQUEST, result_url=RESULT,
                               snapshot_directory=directory, load_token=lambda: calls.append("token"),
                               check=lambda *_args, **_kwargs: SimpleNamespace(
                                   scanned_style_codes=1, stockx_error_style_codes=[],
                                   unresolved_style_codes=[], candidates=[]),
                               journal=CatalogueJournal(tmp_path / "journal"))

    assert worker().poll_once() == "completed"
    first = queue.messages[RESULT][0]["Body"]
    queue.messages[REQUEST].append(original)
    assert worker().poll_once() == "completed"
    assert queue.messages[RESULT][1]["Body"] == first
    assert calls == ["token"]
    assert bridge.poll_once() == bridge.poll_once() == "completed"
    assert len(_events(engine)) == 2


def test_delivery_sweeps_offline_pc_even_when_result_transport_is_down(bridge_parts):
    from mobile_app.catalogue_delivery import IsolatedCatalogueDelivery

    bridge, queue, _, engine, _ = bridge_parts
    now = datetime.now(timezone.utc)
    bridge.now = lambda: now
    request_id = uuid4().hex
    bridge.submit(owner="approved-user", request_id=request_id, style_code="STYLE-1", discount_percent="0")
    bridge.now = lambda: now + timedelta(minutes=11)

    def unavailable(**_kwargs):
        raise RuntimeError("synthetic secret provider details")

    queue.receive_message = unavailable
    delivery = IsolatedCatalogueDelivery(bridge)
    assert delivery.tick() == {"status": "delivery_unavailable", "reviewed": 1}
    assert delivery.tick() == {"status": "delivery_unavailable", "reviewed": 0}
    assert bridge.status(owner="approved-user", request_id=request_id)["status"] == "needs_review"
    assert "synthetic secret" not in str(_events(engine))


def test_one_style_round_trip_records_safe_durable_activity(bridge_parts):
    bridge, queue, directory, engine, _ = bridge_parts
    calls = []

    def check(discount, *, products):
        calls.append((discount, products))
        candidate = SimpleNamespace(style_code="STYLE-1", product="Sample shoe", best_size="9W",
                                    estimated_profit=35.25)
        return SimpleNamespace(scanned_style_codes=1, stockx_error_style_codes=[],
                               unresolved_style_codes=[], candidates=[candidate])

    worker = CatalogueWorker(client=queue, request_url=REQUEST, result_url=RESULT,
                             snapshot_directory=directory, load_token=lambda: calls.append("token"), check=check)
    request_id = uuid4().hex
    assert bridge.submit(owner="approved-user", request_id=request_id, style_code="STYLE-1",
                         discount_percent="20.00") == {"request_id": request_id, "status": "queued"}
    assert worker.poll_once() == "completed"
    assert bridge.poll_once() == "completed"
    assert calls[0] == "token"
    assert calls[1][0] == 20.0 and len(calls[1][1]) == 1
    events = _events(engine)
    assert len(events) == 2
    assert events[0]["status"] == "started"
    assert events[1]["status"] == "completed"
    assert "35.25" in events[1]["summary"]
    assert "access_token" not in json.dumps([dict(event) for event in events])
    assert queue.messages[REQUEST] == queue.messages[RESULT] == []


def test_result_redelivery_is_idempotent_after_activity_commit(bridge_parts):
    bridge, queue, directory, engine, _ = bridge_parts
    request_id = uuid4().hex
    bridge.submit(owner="approved-user", request_id=request_id, style_code="STYLE-1", discount_percent="0")
    worker = CatalogueWorker(client=queue, request_url=REQUEST, result_url=RESULT,
                             snapshot_directory=directory, load_token=lambda: None,
                             check=lambda *_args, **_kwargs: SimpleNamespace(
                                 scanned_style_codes=1, stockx_error_style_codes=[],
                                 unresolved_style_codes=[], candidates=[]))
    assert worker.poll_once() == "completed"
    original = dict(queue.messages[RESULT][0])
    assert bridge.poll_once() == "completed"
    queue.messages[RESULT].append(original)
    assert bridge.poll_once() == "completed"
    assert len(_events(engine)) == 2


def test_conflicting_worker_restart_result_is_reviewable_and_not_overwritten(bridge_parts):
    bridge, queue, directory, engine, _ = bridge_parts
    request_id = uuid4().hex
    bridge.submit(owner="approved-user", request_id=request_id, style_code="STYLE-1", discount_percent="0")
    original_request = dict(queue.messages[REQUEST][0])

    def check(profit):
        return lambda *_args, **_kwargs: SimpleNamespace(
            scanned_style_codes=1, stockx_error_style_codes=[], unresolved_style_codes=[],
            candidates=[SimpleNamespace(style_code="STYLE-1", product="Sample shoe",
                                        best_size="9W", estimated_profit=profit)])

    first = CatalogueWorker(client=queue, request_url=REQUEST, result_url=RESULT,
                            snapshot_directory=directory, load_token=lambda: None, check=check(35))
    assert first.poll_once() == "completed"
    assert bridge.poll_once() == "completed"
    queue.messages[REQUEST].append(original_request)
    restarted = CatalogueWorker(client=queue, request_url=REQUEST, result_url=RESULT,
                                snapshot_directory=directory, load_token=lambda: None, check=check(45))
    assert restarted.poll_once() == "completed"
    assert bridge.poll_once() == "needs_review"
    events = _events(engine)
    assert len(events) == 3
    assert "35.00" in events[1]["summary"]
    assert "conflicting results" in events[2]["title"].lower()
    assert "45.00" not in json.dumps([dict(event) for event in events])


def test_retry_after_ambiguous_queue_failure_never_claims_queued(bridge_parts):
    bridge, queue, _, engine, _ = bridge_parts
    request_id = uuid4().hex
    original = queue.send_message

    def fail(*, QueueUrl, MessageBody):
        raise RuntimeError("secret in provider exception")

    queue.send_message = fail
    with pytest.raises(CatalogueBridgeError, match="could not be queued"):
        bridge.submit(owner="approved-user", request_id=request_id,
                      style_code="STYLE-1", discount_percent="0")
    assert [event["status"] for event in _events(engine)] == ["started", "failed"]
    queue.send_message = original
    assert bridge.submit(owner="approved-user", request_id=request_id,
                         style_code="STYLE-1", discount_percent="0")["status"] == "queue_failed"
    assert queue.sent == []


def test_retry_after_prior_submission_is_marked_unknown_not_queued(bridge_parts):
    bridge, queue, _, _, _ = bridge_parts
    request_id = uuid4().hex
    assert bridge.submit(owner="approved-user", request_id=request_id,
                         style_code="STYLE-1", discount_percent="0")["status"] == "queued"
    assert bridge.submit(owner="approved-user", request_id=request_id,
                         style_code="STYLE-1", discount_percent="0")["status"] == "submission_unknown"
    assert len(queue.sent) == 1


def test_expired_request_is_durably_marked_for_review_without_queue_or_stockx(bridge_parts):
    bridge, queue, _, engine, path = bridge_parts
    started = datetime(2026, 11, 15, 10, 0, tzinfo=timezone.utc)
    bridge.now = lambda: started
    request_id = uuid4().hex
    bridge.submit(owner="approved-user", request_id=request_id,
                  style_code="STYLE-1", discount_percent="0")
    assert bridge.status(owner="approved-user", request_id=request_id)["status"] == "pending"
    queued_before = list(queue.sent)
    queue.send_message = lambda **_kwargs: pytest.fail("Sweep must not send a queue request")
    queue.receive_message = lambda **_kwargs: pytest.fail("Sweep must not poll queues")
    replacement = IsolatedCatalogueBridge(
        engine=engine, scope="isolated_test", test_database_path=path,
        client=queue, request_url=REQUEST, result_url=RESULT,
        now=lambda: started + timedelta(seconds=601),
    )

    assert replacement.sweep_expired() == {"reviewed": 1, "next_after": None}
    assert replacement.status(owner="approved-user", request_id=request_id)["status"] == "needs_review"
    assert replacement.sweep_expired() == {"reviewed": 0, "next_after": None}
    assert queue.sent == queued_before
    events = _events(engine)
    assert [event["status"] for event in events] == ["started", "needs_review"]
    assert events[1]["event_key"] == f"catalogue:{request_id}:timeout"
    assert "STYLE-1" not in events[1]["summary"]


def test_timeout_sweep_uses_bounded_cursor_and_waits_until_deadline(bridge_parts):
    bridge, queue, _, engine, _ = bridge_parts
    started = datetime(2026, 11, 15, 10, 0, tzinfo=timezone.utc)
    bridge.now = lambda: started
    ids = [uuid4().hex, uuid4().hex]
    for request_id in ids:
        bridge.submit(owner="approved-user", request_id=request_id,
                      style_code="STYLE-1", discount_percent="0")
    bridge.now = lambda: started + timedelta(seconds=599)
    assert bridge.sweep_expired(limit=1) == {"reviewed": 0, "next_after": 1}
    bridge.now = lambda: started + timedelta(seconds=601)
    first = bridge.sweep_expired(limit=1)
    assert first == {"reviewed": 1, "next_after": 1}
    second = bridge.sweep_expired(limit=1, after=first["next_after"])
    assert second == {"reviewed": 1, "next_after": None}
    assert [event["status"] for event in _events(engine)].count("needs_review") == 2
    assert len(queue.sent) == 2


def test_completed_request_is_not_marked_timed_out(bridge_parts):
    bridge, queue, directory, engine, _ = bridge_parts
    started = datetime(2026, 11, 15, 10, 0, tzinfo=timezone.utc)
    bridge.now = lambda: started
    request_id = uuid4().hex
    bridge.submit(owner="approved-user", request_id=request_id,
                  style_code="STYLE-1", discount_percent="0")
    worker = CatalogueWorker(client=queue, request_url=REQUEST, result_url=RESULT,
                             snapshot_directory=directory, load_token=lambda: None,
                             check=lambda *_args, **_kwargs: SimpleNamespace(
                                 scanned_style_codes=1, stockx_error_style_codes=[],
                                 unresolved_style_codes=[], candidates=[]),
                             now=lambda: started + timedelta(seconds=10))
    assert worker.poll_once() == "completed"
    bridge.now = lambda: started + timedelta(seconds=11)
    assert bridge.poll_once() == "completed"
    bridge.now = lambda: started + timedelta(seconds=601)
    assert bridge.sweep_expired()["reviewed"] == 0
    assert bridge.status(owner="approved-user", request_id=request_id)["status"] == "completed"
    assert len(_events(engine)) == 2


def test_late_validated_result_resolves_displayed_timeout_but_keeps_warning(bridge_parts):
    bridge, queue, directory, engine, _ = bridge_parts
    started = datetime(2026, 11, 15, 10, 0, tzinfo=timezone.utc)
    bridge.now = lambda: started
    request_id = uuid4().hex
    bridge.submit(owner="approved-user", request_id=request_id,
                  style_code="STYLE-1", discount_percent="0")
    worker = CatalogueWorker(client=queue, request_url=REQUEST, result_url=RESULT,
                             snapshot_directory=directory, load_token=lambda: None,
                             check=lambda *_args, **_kwargs: SimpleNamespace(
                                 scanned_style_codes=1, stockx_error_style_codes=[],
                                 unresolved_style_codes=[], candidates=[]),
                             now=lambda: started + timedelta(seconds=590))
    assert worker.poll_once() == "completed"
    bridge.now = lambda: started + timedelta(seconds=601)
    assert bridge.sweep_expired()["reviewed"] == 1
    assert bridge.status(owner="approved-user", request_id=request_id)["status"] == "needs_review"
    assert bridge.poll_once() == "completed"
    assert bridge.status(owner="approved-user", request_id=request_id)["status"] == "completed"
    assert [event["status"] for event in _events(engine)] == ["started", "needs_review", "completed"]


def test_missing_style_never_reads_token_and_records_review(bridge_parts):
    bridge, queue, directory, engine, _ = bridge_parts
    bridge.submit(owner="approved-user", request_id=uuid4().hex,
                  style_code="UNKNOWN-1", discount_percent="0")
    worker = CatalogueWorker(client=queue, request_url=REQUEST, result_url=RESULT,
                             snapshot_directory=directory,
                             load_token=lambda: pytest.fail("Unknown style must not read token"),
                             check=lambda *_args, **_kwargs: pytest.fail("Unknown style must not check StockX"))
    assert worker.poll_once() == "unavailable"
    assert bridge.poll_once() == "unavailable"
    assert _events(engine)[1]["status"] == "needs_review"


def test_orphan_and_wrong_style_results_are_discarded(bridge_parts):
    bridge, queue, _, engine, _ = bridge_parts
    request = request_message(uuid4().hex, "STYLE-1", "0")
    queue.send_message(QueueUrl=RESULT, MessageBody=encode({
        "version": 1, "request_id": request["request_id"], "style_code": "STYLE-1",
        "discount_percent": "0", "status": "completed", "candidate": None,
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }))
    assert bridge.poll_once() == "discarded"
    assert _events(engine) == []

    bridge.submit(owner="approved-user", request_id=request["request_id"],
                  style_code="STYLE-1", discount_percent="0")
    queue.send_message(QueueUrl=RESULT, MessageBody=encode({
        "version": 1, "request_id": request["request_id"], "style_code": "OTHER-1",
        "discount_percent": "0", "status": "completed", "candidate": None,
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }))
    assert bridge.poll_once() == "needs_review"
    assert len(_events(engine)) == 2
    assert _events(engine)[1]["status"] == "needs_review"
    assert bridge.status(owner="approved-user", request_id=request["request_id"])["status"] == "needs_review"


def test_malformed_result_with_known_id_records_generic_review(bridge_parts):
    bridge, queue, _, engine, _ = bridge_parts
    request_id = uuid4().hex
    bridge.submit(owner="approved-user", request_id=request_id,
                  style_code="STYLE-1", discount_percent="0")
    queue.send_message(QueueUrl=RESULT, MessageBody=encode({
        "version": 1, "request_id": request_id,
        "raw_provider_reply": "access_token=private-token",
    }))
    assert bridge.poll_once() == "needs_review"
    events = _events(engine)
    assert len(events) == 2 and events[1]["status"] == "needs_review"
    assert "private-token" not in json.dumps([dict(event) for event in events])


@pytest.mark.parametrize("bad", ["NaN", "100", "-1", "20.001", "Bearer-token"])
def test_invalid_discount_never_sends_a_request(bridge_parts, bad):
    bridge, queue, _, _, _ = bridge_parts
    with pytest.raises(ValueError, match="Discount"):
        bridge.submit(owner="approved-user", request_id=uuid4().hex,
                      style_code="STYLE-1", discount_percent=bad)
    assert queue.sent == []


def test_messages_reject_command_url_identity_and_cross_account_queues():
    with pytest.raises(ValueError, match="style"):
        request_message(uuid4().hex, "https://bad.example/check", "0")
    with pytest.raises(ValueError, match="UUID"):
        request_message("not-a-uuid", "STYLE-1", "0")
    with pytest.raises(ValueError, match="queues"):
        queue_urls(REQUEST, "https://sqs.ca-central-1.amazonaws.com/999999999999/catalogue-results")
    good = request_message(uuid4().hex, "STYLE-1", "0")
    forged = {**good, "style_code": "STYLE-2"}
    assert parse_request(encode(good))["request_id"] == good["request_id"]
    with pytest.raises(ValueError, match="match"):
        parse_result({"version": 1, "request_id": good["request_id"], "style_code": "STYLE-2",
                      "discount_percent": "0", "status": "completed", "candidate": None,
                      "finished_at": datetime.now(timezone.utc).isoformat()}, expected_request=good)
    assert forged["style_code"] != good["style_code"]


def test_bridge_refuses_default_or_missing_test_database(tmp_path, bridge_parts):
    _, queue, _, engine, path = bridge_parts
    with pytest.raises(ValueError, match="isolated test"):
        IsolatedCatalogueBridge(engine=engine, scope="production", test_database_path=path,
                                client=queue, request_url=REQUEST, result_url=RESULT)
    with pytest.raises(ValueError, match="existing isolated SQLite"):
        IsolatedCatalogueBridge(engine=engine, scope="isolated_test", test_database_path=tmp_path / "wrong.db",
                                client=queue, request_url=REQUEST, result_url=RESULT)


def test_app_route_requires_business_session_exact_origin_and_explicit_bridge(bridge_parts):
    bridge, queue, _, _, _ = bridge_parts
    with pytest.raises(ValueError, match="business sign-in"):
        create_app(catalogue_bridge=bridge)
    app = create_app(inventory_mode="business_readonly", catalogue_bridge=bridge)
    protect_business(app, origin=ORIGIN,
                     issuer="https://cognito-idp.ca-central-1.amazonaws.com/ca-central-1_Test123",
                     client_id="testclient123", allowed_emails=["owner@example.test"],
                     session_key="test-session-key-" * 5)
    client = app.test_client()
    body = {"request_id": uuid4().hex, "style_code": "STYLE-1", "discount_percent": "0"}
    headers = {"Origin": ORIGIN, "X-Scan-Request": "1", "Sec-Fetch-Site": "same-origin"}
    assert client.post("/api/catalogue/check", json=body, headers=headers, base_url=ORIGIN).status_code == 401
    with client.session_transaction(base_url=ORIGIN) as session:
        session["business_user"] = "approved-user"
        session["business_until"] = int(time.time()) + 600
    assert client.get("/api/catalogue/check/capability", base_url=ORIGIN).json == {"available": True}
    assert client.post("/api/catalogue/check", json=body, headers={**headers, "Origin": "https://evil.test"},
                       base_url=ORIGIN).status_code == 403
    assert client.post("/api/catalogue/check", json=body, headers={"Origin": ORIGIN},
                       base_url=ORIGIN).status_code == 403
    assert queue.sent == []
    assert client.post("/api/catalogue/check", json=body, headers=headers, base_url=ORIGIN).status_code == 202
    assert len(queue.sent) == 1
    signed_cookie = client.get_cookie("__Host-inventoryiq_session", domain="inventory.example.test")
    assert signed_cookie is not None
    client.set_cookie("__Host-inventoryiq_session", signed_cookie.value, domain="private.internal")
    internal_body = {**body, "request_id": uuid4().hex}
    assert client.post("/api/catalogue/check", json=internal_body, headers=headers,
                       base_url="http://private.internal").status_code == 202
    assert len(queue.sent) == 2
    assert client.get(f"/api/catalogue/check/{body['request_id']}", base_url=ORIGIN).json == {
        "request_id": body["request_id"], "status": "pending", "candidate": None,
    }
    assert bridge.status(owner="different-user", request_id=body["request_id"]) is None
    assert create_app(inventory_mode="business_readonly").test_client().post(
        "/api/catalogue/check", json=body, headers=headers, base_url=ORIGIN).status_code == 401
