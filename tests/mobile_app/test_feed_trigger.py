import json
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select

from mobile_app.business_auth import protect_business
from mobile_app.server import create_app
from mobile_app.feed_trigger import (
    ACK_GRACE_SECONDS, EXPIRY_SECONDS, RUN_SECONDS, FeedScanBridge, FeedScanBusy, FeedScanWorker, FeedTriggerError,
    encode, parse_request, parse_result, request_message, result_message,
)
from scripts.run_feed_worker import local_scrape, main as worker_main
from services.database_tables import activity_events, metadata


REQUEST = "https://sqs.ca-central-1.amazonaws.com/123456789012/feed-trigger-requests"
RESULT = "https://sqs.ca-central-1.amazonaws.com/123456789012/feed-trigger-results"
ORIGIN = "https://inventory.example.test"
VERSION = "a" * 32
START = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.value = START

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)


class FakeQueues:
    def __init__(self):
        self.messages = {REQUEST: [], RESULT: []}
        self.sent = []
        self.fail_send = set()
        self.fail_delete = set()

    def send_message(self, *, QueueUrl, MessageBody):
        if QueueUrl in self.fail_send:
            raise RuntimeError("queue down")
        self.sent.append((QueueUrl, MessageBody))
        self.messages[QueueUrl].append({"Body": MessageBody, "ReceiptHandle": uuid4().hex})

    def receive_message(self, *, QueueUrl, **_options):
        messages = self.messages[QueueUrl]
        return {"Messages": messages[:1]} if messages else {}

    def delete_message(self, *, QueueUrl, ReceiptHandle):
        if QueueUrl in self.fail_delete:
            raise RuntimeError("delete failed")
        self.messages[QueueUrl] = [row for row in self.messages[QueueUrl] if row["ReceiptHandle"] != ReceiptHandle]


class Scraper:
    def __init__(self, clock):
        self.clock, self.calls, self.fail = clock, 0, False
        self.summary = {"products": 261, "new": 3, "price_changes": 8}

    def __call__(self, progress):
        self.calls += 1
        if self.fail:
            raise RuntimeError("selenium crashed")
        progress(2, 40)
        progress(3, 60)          # within 5 s of the previous one: not sent
        self.clock.advance(6)
        progress(4, 80)
        return dict(self.summary)


@pytest.fixture
def parts(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'feed.sqlite3'}")
    metadata.create_all(engine, tables=[activity_events])
    clock, queue = Clock(), FakeQueues()
    bridge = FeedScanBridge(engine=engine, client=queue, request_url=REQUEST, result_url=RESULT, now=clock)
    scraper = Scraper(clock)
    published = []
    worker = FeedScanWorker(client=queue, request_url=REQUEST, result_url=RESULT, scrape=scraper,
                           publish=lambda: published.append(1) or VERSION, now=clock)
    yield SimpleParts(bridge, worker, queue, clock, engine, scraper, published)
    engine.dispose()


class SimpleParts:
    def __init__(self, bridge, worker, queue, clock, engine, scraper, published):
        self.bridge, self.worker, self.queue, self.clock = bridge, worker, queue, clock
        self.engine, self.scraper, self.published = engine, scraper, published

    def drain(self):
        out = []
        while self.queue.messages[RESULT]:
            out.append(self.bridge.poll_once())
        return out

    def keys(self):
        with self.engine.connect() as connection:
            return [row[0] for row in connection.execute(select(activity_events.c.event_key).order_by(activity_events.c.id))]

    def events(self):
        with self.engine.connect() as connection:
            return connection.execute(select(activity_events).order_by(activity_events.c.id)).mappings().all()

    def status(self):
        return self.bridge.status(owner="owner")


def start(p, request_id=None):
    request_id = request_id or uuid4().hex
    return request_id, p.bridge.start(owner="owner", request_id=request_id)


def raw_result(p, request_id, event, sent_at=None, **fields):
    request = _saved_request(p, request_id)
    return {"version": 1, "request_id": request_id, "event": event,
            "sent_at": (sent_at or p.clock()).isoformat(), **fields}, request


def _saved_request(p, request_id):
    with p.engine.connect() as connection:
        detail = connection.execute(select(activity_events.c.detail).where(
            activity_events.c.event_key == f"feed:{request_id}:requested")).scalar_one()
    return json.loads(detail)["request"]


def push(p, body):
    p.queue.send_message(QueueUrl=RESULT, MessageBody=body if isinstance(body, str) else json.dumps(body))


def test_happy_path_request_ack_progress_completed_and_last_result(parts):
    p = parts
    request_id, view = start(p)
    assert view["status"] == "pending" and view["request_id"] == request_id
    assert len(p.queue.messages[REQUEST]) == 1
    request = json.loads(p.queue.messages[REQUEST][0]["Body"])
    assert request["expires_at"] == (START + timedelta(seconds=EXPIRY_SECONDS)).isoformat()

    assert p.worker.poll_once() == "completed"
    assert p.scraper.calls == 1 and p.published == [1]
    assert p.queue.messages[REQUEST] == []                      # deleted before the scan ran
    events = [json.loads(m["Body"])["event"] for m in p.queue.messages[RESULT]]
    assert events == ["started", "progress", "progress", "completed"]   # third progress was throttled, 2 sent

    assert p.drain() == ["started", "progress", "progress", "completed"]
    snapshot = p.status()
    assert snapshot["enabled"] is True
    assert snapshot["scan"]["status"] == "completed"
    assert snapshot["scan"]["summary"]["products"] == 261
    assert snapshot["last_completed"] == {"request_id": request_id, "products": 261, "new": 3, "price_changes": 8,
                                         "finished_at": p.clock().isoformat(), "published_version": VERSION}
    assert p.keys() == [f"feed:{request_id}:requested", f"feed:{request_id}:ack", f"feed:{request_id}:result"]
    done = p.events()[-1]
    assert (done["kind"], done["status"], done["summary"]) == (
        "feed.scan", "completed", "261 products, 3 new, 8 price changes.")


def test_progress_is_visible_while_running_and_previous_result_stays(parts):
    p = parts
    first, _ = start(p)
    p.worker.poll_once(); p.drain()
    p.clock.advance(60)
    second, _ = start(p)
    p.clock.advance(1)
    ack, _ = raw_result(p, second, "started")
    push(p, ack)
    assert p.drain() == ["started"]
    progress, _ = raw_result(p, second, "progress", pages=2, products=40)
    push(p, progress)
    assert p.drain() == ["progress"]
    snapshot = p.status()
    assert snapshot["scan"]["status"] == "started"
    assert snapshot["scan"]["progress"]["products"] == 40
    assert snapshot["last_completed"]["request_id"] == first   # previous completed result still shown


def test_offline_pc_is_not_started_and_a_stale_request_is_never_run(parts):
    p = parts
    request_id, _ = start(p)
    p.clock.advance(EXPIRY_SECONDS + 1)
    assert p.status()["scan"]["status"] == "pending"          # grace for app-side queue polling
    p.clock.advance(ACK_GRACE_SECONDS)
    scan = p.status()["scan"]
    assert (scan["status"], scan["reason"]) == ("not_started", "no_acknowledgement")
    assert p.bridge.sweep() == {"settled": 1}
    assert p.bridge.sweep() == {"settled": 0}
    assert f"feed:{request_id}:not_started" in p.keys()
    skipped = [event for event in p.events() if event["event_key"].endswith(":not_started")][0]
    assert (skipped["status"], skipped["severity"]) == ("skipped", "warning")

    # The PC comes back and finds the stale request: refused, no ack, no scrape, no publish.
    assert p.worker.poll_once() == "refused"
    assert p.scraper.calls == 0 and p.published == []
    assert p.queue.messages[REQUEST] == [] and p.queue.messages[RESULT] == []
    assert p.status()["scan"]["status"] == "not_started"
    assert p.status()["last_completed"] is None


def test_worker_refuses_request_exactly_at_expiry_and_one_second_before_it_runs(parts):
    p = parts
    start(p)
    p.clock.advance(EXPIRY_SECONDS)
    assert p.worker.poll_once() == "refused"
    assert p.scraper.calls == 0
    p.clock.advance(ACK_GRACE_SECONDS + 1)       # the first scan is now not_started, so a retry may start
    start(p)
    p.clock.advance(EXPIRY_SECONDS - 1)          # 29 s after this request was created
    assert p.worker.poll_once() == "completed"


def test_stale_ack_for_a_not_started_scan_is_review_never_revived(parts):
    p = parts
    request_id, _ = start(p)
    p.clock.advance(EXPIRY_SECONDS + ACK_GRACE_SECONDS + 1)
    ack, _ = raw_result(p, request_id, "started", sent_at=START + timedelta(seconds=10))
    push(p, ack)
    assert p.drain() == ["needs_review"]
    assert f"feed:{request_id}:ack" not in p.keys()
    assert f"feed:{request_id}:not_started" in p.keys() and f"feed:{request_id}:late_message" in p.keys()
    assert p.status()["scan"]["status"] == "needs_review"
    done, _ = raw_result(p, request_id, "completed", products=10, new=0, price_changes=0, published_version=VERSION)
    push(p, done)
    assert p.drain() == ["needs_review"]
    assert p.status()["last_completed"] is None


def test_ack_sent_after_expiry_is_rejected_as_malformed(parts):
    p = parts
    request_id, _ = start(p)
    p.clock.advance(EXPIRY_SECONDS + 2)
    late, _ = raw_result(p, request_id, "started")        # sent_at is already past expiry
    push(p, late)
    assert p.drain() == ["needs_review"]
    assert f"feed:{request_id}:invalid_result" in p.keys() and f"feed:{request_id}:ack" not in p.keys()


def test_idempotent_repeat_returns_same_scan_without_resending(parts):
    p = parts
    request_id, first = start(p)
    again = p.bridge.start(owner="owner", request_id=request_id)
    assert again == first and len(p.queue.sent) == 1
    with pytest.raises(ValueError, match="reused"):
        p.bridge.start(owner="someone-else", request_id=request_id)
    with pytest.raises(ValueError, match="UUID"):
        p.bridge.start(owner="owner", request_id="not-a-uuid")
    p.clock.advance(EXPIRY_SECONDS + ACK_GRACE_SECONDS + 1)
    assert p.bridge.start(owner="owner", request_id=request_id)["status"] == "not_started"
    assert len(p.queue.sent) == 1          # a not-started ID is never revived or resent


def test_second_start_is_refused_while_one_is_pending_or_running_but_retry_works_after(parts):
    p = parts
    first, _ = start(p)
    with pytest.raises(FeedScanBusy) as busy:
        start(p)
    assert busy.value.scan["request_id"] == first and len(p.queue.sent) == 1
    p.clock.advance(1)
    ack, _ = raw_result(p, first, "started")
    push(p, ack); p.drain()
    with pytest.raises(FeedScanBusy):
        start(p)
    p.clock.advance(RUN_SECONDS + 1)       # acknowledged but never finished: failed (timeout), so Retry is allowed
    assert p.status()["scan"]["status"] == "failed" and p.status()["scan"]["reason"] == "timeout"
    second, view = start(p)
    assert view["status"] == "pending" and second != first


def test_queue_failure_on_start_is_not_started_and_never_queued(parts):
    p = parts
    p.queue.fail_send.add(REQUEST)
    request_id = uuid4().hex
    with pytest.raises(FeedTriggerError):
        p.bridge.start(owner="owner", request_id=request_id)
    scan = p.status()["scan"]
    assert (scan["status"], scan["reason"]) == ("not_started", "queue_failed")
    assert p.queue.messages[REQUEST] == []
    p.queue.fail_send.clear()
    assert start(p)[1]["status"] == "pending"      # explicit retry with a new ID


@pytest.mark.parametrize("make", [
    lambda p, i: "not json",
    lambda p, i: "[1,2]",
    lambda p, i: {"version": 1, "request_id": i, "event": "mystery", "sent_at": p.clock().isoformat()},
    lambda p, i: {"version": 2, "request_id": i, "event": "started", "sent_at": p.clock().isoformat()},
    lambda p, i: {"version": 1, "request_id": i, "event": "started", "sent_at": p.clock().isoformat(), "extra": 1},
    lambda p, i: {"version": 1, "request_id": i, "event": "started", "sent_at": "yesterday"},
    lambda p, i: {"version": 1, "request_id": i, "event": "started", "sent_at": datetime(2026, 11, 16, 12).isoformat()},
    lambda p, i: {"version": 1, "request_id": i, "event": "started",
                  "sent_at": (p.clock() + timedelta(minutes=5)).isoformat()},
    lambda p, i: {"version": 1, "request_id": i, "event": "progress", "sent_at": p.clock().isoformat(),
                  "pages": True, "products": 1},
    lambda p, i: {"version": 1, "request_id": i, "event": "progress", "sent_at": p.clock().isoformat(),
                  "pages": 1001, "products": 1},
    lambda p, i: {"version": 1, "request_id": i, "event": "progress", "sent_at": p.clock().isoformat(),
                  "pages": 1, "products": -1},
    lambda p, i: {"version": 1, "request_id": i, "event": "completed", "sent_at": p.clock().isoformat(),
                  "products": 5, "new": 6, "price_changes": 0, "published_version": VERSION},
    lambda p, i: {"version": 1, "request_id": i, "event": "completed", "sent_at": p.clock().isoformat(),
                  "products": 5.0, "new": 0, "price_changes": 0, "published_version": VERSION},
    lambda p, i: {"version": 1, "request_id": i, "event": "completed", "sent_at": p.clock().isoformat(),
                  "products": 5, "new": 0, "price_changes": 0, "published_version": "../etc"},
    lambda p, i: {"version": 1, "request_id": i, "event": "failed", "sent_at": p.clock().isoformat(),
                  "reason": "because"},
])
def test_malformed_result_for_a_known_scan_is_review_never_success(parts, make):
    p = parts
    request_id, _ = start(p)
    p.clock.advance(1)
    push(p, make(p, request_id))
    # "not json" style bodies have no request id and are discarded; the rest are reviews.
    outcome = p.drain()
    assert outcome in (["discarded"], ["needs_review"])
    if outcome == ["needs_review"]:
        assert p.status()["scan"]["status"] == "needs_review"
        assert f"feed:{request_id}:invalid_result" in p.keys()
    else:
        assert p.status()["scan"]["status"] == "pending"
    assert p.status()["last_completed"] is None
    assert all(not key.endswith(":result") for key in p.keys())
    assert p.queue.messages[RESULT] == []


def test_result_for_unknown_or_other_request_is_discarded(parts):
    p = parts
    start(p)
    push(p, {"version": 1, "request_id": uuid4().hex, "event": "started", "sent_at": p.clock().isoformat()})
    assert p.drain() == ["discarded"]
    assert p.status()["scan"]["status"] == "pending"


def test_duplicate_completion_is_idempotent_and_conflicting_completion_needs_review(parts):
    p = parts
    request_id, _ = start(p)
    p.worker.poll_once(); p.drain()
    same, _ = raw_result(p, request_id, "completed", products=261, new=3, price_changes=8, published_version=VERSION)
    push(p, same)
    assert p.drain() == ["duplicate"]
    assert p.status()["scan"]["status"] == "completed"
    other, _ = raw_result(p, request_id, "completed", products=1, new=0, price_changes=0, published_version=VERSION)
    push(p, other)
    assert p.drain() == ["needs_review"]
    assert p.status()["scan"]["status"] == "needs_review"
    assert p.status()["last_completed"]["products"] == 261       # saved result never overwritten
    reordered, _ = raw_result(p, request_id, "progress", pages=1, products=1)
    push(p, reordered)
    assert p.drain() == ["needs_review"]


def test_reordered_progress_after_completion_is_ignored(parts):
    p = parts
    request_id, _ = start(p)
    p.worker.poll_once(); p.drain()
    late, _ = raw_result(p, request_id, "progress", pages=1, products=1)
    push(p, late)
    assert p.drain() == ["ignored"]
    assert p.status()["scan"]["status"] == "completed"


def test_progress_with_a_known_total_is_stored_and_a_missing_total_stays_none(parts):
    p = parts
    request_id, _ = start(p)
    ack, _ = raw_result(p, request_id, "started")
    push(p, ack)
    with_total, _ = raw_result(p, request_id, "progress", pages=2, products=12, total=40)
    push(p, with_total)
    assert p.drain() == ["started", "progress"]
    assert p.status()["scan"]["progress"] == {"pages": 2, "products": 12, "total": 40,
                                              "sent_at": p.clock().isoformat()}
    without, _ = raw_result(p, request_id, "progress", pages=3, products=15)
    push(p, without)
    assert p.drain() == ["progress"]
    assert p.status()["scan"]["progress"]["total"] is None
    assert p.status()["scan"]["status"] == "started"      # progress is never an outcome
    assert p.status()["last_completed"] is None
    assert [key.split(":")[-1] for key in p.keys()] == ["requested", "ack"]


@pytest.mark.parametrize("fields", [
    {"pages": 1, "products": 50, "total": 40},            # total below what was found
    {"pages": 1, "products": 5, "total": "9"},
    {"pages": 1, "products": 5, "total": -1},
    {"pages": 1, "products": 5, "totals": 9},             # unknown extra field
])
def test_invalid_progress_total_is_review_never_a_result(parts, fields):
    p = parts
    request_id, _ = start(p)
    body, _ = raw_result(p, request_id, "progress", **fields)
    push(p, body)
    assert p.drain() == ["needs_review"]
    assert p.status()["scan"]["status"] == "needs_review"
    assert p.status()["last_completed"] is None


def test_progress_after_a_failed_scan_is_ignored_and_keeps_the_failure(parts):
    p = parts
    p.scraper.fail = True
    request_id, _ = start(p)
    assert p.worker.poll_once() == "failed"
    assert p.drain() == ["started", "failed"]
    late, _ = raw_result(p, request_id, "progress", pages=9, products=90, total=100)
    push(p, late)
    assert p.drain() == ["ignored"]
    assert p.status()["scan"]["status"] == "failed"
    assert p.status()["scan"]["progress"] is None


def test_worker_sends_total_only_when_known_and_consistent(parts):
    p = parts
    start(p)
    request = json.loads(p.queue.messages[REQUEST][0]["Body"])
    sent = []

    def scrape(progress):
        progress(1, 10, 40)
        p.clock.advance(6)
        progress(2, 50, 40)          # an estimate below what was already found is dropped
        p.clock.advance(6)
        progress(3, 60)
        return {"products": 60, "new": 0, "price_changes": 0}

    p.worker.scrape = scrape
    assert p.worker.poll_once() == "completed"
    progress_messages = [json.loads(m["Body"]) for m in p.queue.messages[RESULT]
                         if json.loads(m["Body"])["event"] == "progress"]
    assert [(m["products"], m.get("total")) for m in progress_messages] == [(10, 40), (50, None), (60, None)]
    assert request["request_id"] == progress_messages[0]["request_id"]


def test_scrape_failure_and_publish_failure_are_reported_and_leave_previous_result(parts):
    p = parts
    first, _ = start(p)
    p.worker.poll_once(); p.drain()
    p.clock.advance(60)
    p.scraper.fail = True
    second, _ = start(p)
    assert p.worker.poll_once() == "failed"
    assert p.published == [1]                       # no publication for the failed scrape
    assert p.drain() == ["started", "failed"]
    scan = p.status()
    assert (scan["scan"]["status"], scan["scan"]["reason"]) == ("failed", "scrape_failed")
    assert scan["last_completed"]["request_id"] == first
    failed = [e for e in p.events() if e["event_key"] == f"feed:{second}:failed"][0]
    assert (failed["status"], failed["severity"]) == ("failed", "error")

    p.clock.advance(60)
    p.scraper.fail = False
    p.worker.publish = lambda: (_ for _ in ()).throw(RuntimeError("s3 denied"))
    start(p)
    assert p.worker.poll_once() == "failed"
    p.drain()
    assert p.status()["scan"]["reason"] == "publish_failed"
    assert p.status()["last_completed"]["request_id"] == first


def test_completion_after_run_timeout_is_review(parts):
    p = parts
    request_id, _ = start(p)
    p.clock.advance(1)
    ack, _ = raw_result(p, request_id, "started")
    push(p, ack); p.drain()
    p.clock.advance(RUN_SECONDS + 1)
    assert p.bridge.sweep() == {"settled": 1}
    assert f"feed:{request_id}:timeout" in p.keys()
    done, _ = raw_result(p, request_id, "completed", products=1, new=0, price_changes=0, published_version=VERSION)
    push(p, done)
    assert p.drain() == ["needs_review"]
    assert p.status()["last_completed"] is None


def test_early_outcome_without_ack_in_time_acknowledges_implicitly(parts):
    p = parts
    request_id, _ = start(p)
    p.clock.advance(5)
    progress, _ = raw_result(p, request_id, "progress", pages=1, products=2)
    push(p, progress)
    assert p.drain() == ["progress"]
    assert f"feed:{request_id}:ack" in p.keys()
    assert p.status()["scan"]["status"] == "started"


def test_restart_and_other_devices_read_state_from_activity(parts):
    p = parts
    request_id, _ = start(p)
    p.clock.advance(1)
    ack, _ = raw_result(p, request_id, "started")
    push(p, ack); p.drain()
    reborn = FeedScanBridge(engine=p.engine, client=FakeQueues(), request_url=REQUEST, result_url=RESULT, now=p.clock)
    scan = reborn.status(owner="owner")["scan"]
    assert (scan["status"], scan["request_id"]) == ("started", request_id) and scan["progress"] is None
    with pytest.raises(FeedScanBusy):
        reborn.start(owner="owner", request_id=uuid4().hex)
    done, _ = raw_result(p, request_id, "completed", products=9, new=1, price_changes=2, published_version=VERSION)
    push(p, done); p.drain()
    again = FeedScanBridge(engine=p.engine, client=FakeQueues(), request_url=REQUEST, result_url=RESULT, now=p.clock)
    state = again.status(owner="owner")
    assert state["scan"]["status"] == "completed" and state["last_completed"]["products"] == 9
    assert again.status(owner="other-owner")["scan"] is None     # one owner's scan is not shown to another
    assert again.status(owner="other-owner")["last_completed"]["products"] == 9


def test_worker_refuses_bad_future_malformed_and_repeated_requests_without_running(parts):
    p = parts
    q = p.queue
    for body in ("garbage", encode({"version": 1}), encode({**request_message(uuid4().hex, now=START + timedelta(seconds=60))})):
        q.send_message(QueueUrl=REQUEST, MessageBody=body)
        assert p.worker.poll_once() == "refused"
    request_id = uuid4().hex
    body = encode(request_message(request_id, now=START))
    q.send_message(QueueUrl=REQUEST, MessageBody=body)
    assert p.worker.poll_once() == "completed"
    q.send_message(QueueUrl=REQUEST, MessageBody=body)        # at-least-once redelivery
    assert p.worker.poll_once() == "refused"
    assert p.scraper.calls == 1 and p.published == [1]


def test_worker_does_nothing_when_request_cannot_be_deleted_or_ack_cannot_be_sent(parts):
    p = parts
    q = p.queue
    start(p)
    q.fail_delete.add(REQUEST)
    with pytest.raises(FeedTriggerError, match="nothing was run"):
        p.worker.poll_once()
    assert p.scraper.calls == 0
    q.fail_delete.clear()
    q.fail_send.add(RESULT)
    with pytest.raises(FeedTriggerError):
        p.worker.poll_once()
    assert p.scraper.calls == 0 and p.published == []


def test_worker_rejects_bad_scraper_summary_as_failed_without_publishing(parts):
    p = parts
    p.scraper.summary = {"products": "261", "new": 0, "price_changes": 0}
    start(p)
    assert p.worker.poll_once() == "failed"
    assert p.published == []


def test_message_builders_are_strict(parts):
    request = request_message(uuid4().hex, now=START)
    with pytest.raises(ValueError):
        parse_request({**request, "expires_at": (START + timedelta(minutes=10)).isoformat()}, now=START)
    with pytest.raises(ValueError):
        parse_request(request, now=START + timedelta(seconds=EXPIRY_SECONDS))
    with pytest.raises(ValueError):
        request_message("0" * 32)                       # not a version-4 UUID
    with pytest.raises(ValueError):
        result_message(request, "completed", now=START, products=1, new=0)
    with pytest.raises(ValueError):
        parse_result(encode({"version": 1}), expected_request=request, now=START)


def test_local_scrape_adapter_runs_existing_scraper_and_returns_counts(tmp_path):
    calls = []

    def fake_run(directory, *, scrape, env_file, progress):
        calls.append((directory, scrape, env_file))
        progress(2, 25)
        return {"products": 4, "new": 1, "price_changes": 2, "bytes": 99}

    scrape = local_scrape(tmp_path, run=fake_run)
    seen = []
    assert scrape(lambda pages, products: seen.append((pages, products))) == {
        "products": 4, "new": 1, "price_changes": 2}
    assert calls == [(tmp_path.resolve(), True, None)]
    assert seen == [(2, 25)]                              # the scraper's progress reaches the worker callback


def test_worker_cli_does_nothing_by_default_and_refuses_without_production_factory(capsys, tmp_path, monkeypatch):
    for name in ("PHONE_FEED_REQUEST_QUEUE_URL", "PHONE_FEED_RESULT_QUEUE_URL"):
        monkeypatch.delenv(name, raising=False)
    assert worker_main([]) == 0
    assert "No browser, scraper or AWS access" in capsys.readouterr().out
    assert worker_main(["--run", "--directory", str(tmp_path)]) == 2
    assert "Nothing ran" in capsys.readouterr().out
    seen = []

    class Stub:
        def poll_once(self):
            seen.append(1)
            return "idle"

    assert worker_main(["--run", "--once", "--directory", str(tmp_path)], worker_factory=lambda **_: Stub()) == 0
    assert seen == [1]


def test_routes_exist_only_when_injected_and_enforce_owner_origin_and_busy(parts):
    p = parts
    with pytest.raises(ValueError, match="business sign-in"):
        create_app(feed_trigger=p.bridge)
    plain = create_app(inventory_mode="business_readonly")
    assert plain.test_client().get("/api/feed/scan", base_url=ORIGIN).status_code == 404
    app = create_app(inventory_mode="business_readonly", feed_trigger=p.bridge)
    protect_business(app, origin=ORIGIN,
                     issuer="https://cognito-idp.ca-central-1.amazonaws.com/ca-central-1_Test123",
                     client_id="testclient123", allowed_emails=["owner@example.test"],
                     session_key="test-session-key-" * 5)
    client = app.test_client()
    request_id = uuid4().hex
    headers = {"Origin": ORIGIN, "X-Scan-Request": "1", "Sec-Fetch-Site": "same-origin"}
    assert client.get("/api/feed/scan", base_url=ORIGIN).status_code == 401
    assert client.post("/api/feed/scan", json={"request_id": request_id}, headers=headers, base_url=ORIGIN).status_code == 401
    with client.session_transaction(base_url=ORIGIN) as session:
        session["business_user"] = "owner"
        session["business_until"] = int(time.time()) + 600
    assert client.get("/api/feed/scan", base_url=ORIGIN).json == {"enabled": True, "scan": None, "last_completed": None}
    for bad in ({**headers, "Origin": "https://evil.test"}, {"Origin": ORIGIN}, {**headers, "Sec-Fetch-Site": "cross-site"}):
        assert client.post("/api/feed/scan", json={"request_id": request_id}, headers=bad, base_url=ORIGIN).status_code == 403
    assert client.post("/api/feed/scan", json={"request_id": request_id, "x": 1}, headers=headers,
                       base_url=ORIGIN).status_code == 400
    assert p.queue.sent == []
    reply = client.post("/api/feed/scan", json={"request_id": request_id}, headers=headers, base_url=ORIGIN)
    assert reply.status_code == 202 and reply.json["status"] == "pending" and len(p.queue.sent) == 1
    repeat = client.post("/api/feed/scan", json={"request_id": request_id}, headers=headers, base_url=ORIGIN)
    assert repeat.status_code == 202 and len(p.queue.sent) == 1
    busy = client.post("/api/feed/scan", json={"request_id": uuid4().hex}, headers=headers, base_url=ORIGIN)
    assert busy.status_code == 409 and busy.json["scan"]["request_id"] == request_id
    assert client.get("/api/feed/scan", base_url=ORIGIN).json["scan"]["status"] == "pending"
    assert client.post("/api/feed/scan", json={"request_id": "bad"}, headers=headers, base_url=ORIGIN).status_code == 400
