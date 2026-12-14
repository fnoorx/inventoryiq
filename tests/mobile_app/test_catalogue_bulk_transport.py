from datetime import datetime, timezone
from uuid import uuid4
import json

import pytest

from sqlalchemy import create_engine

from mobile_app.catalogue_bridge import CatalogueBridge, CatalogueWorker
from mobile_app.catalogue_bulk_coordinator import status, submit
from mobile_app.catalogue_bulk_protocol import BulkPageJournal, parse_request, parse_result, request_message, result_message
from services.database_tables import activity_events, metadata


REQUEST = "https://sqs.ca-central-1.amazonaws.com/123456789012/requests"
RESULT = "https://sqs.ca-central-1.amazonaws.com/123456789012/results"
NOW = datetime(2026, 11, 17, tzinfo=timezone.utc)


class Queues:
    def __init__(self):
        self.messages = {REQUEST: [], RESULT: []}
    def send_message(self, *, QueueUrl, MessageBody):
        self.messages[QueueUrl].append({"Body": MessageBody, "ReceiptHandle": uuid4().hex})
    def receive_message(self, *, QueueUrl, **kwargs):
        return {"Messages": self.messages[QueueUrl][:1]}
    def delete_message(self, *, QueueUrl, ReceiptHandle):
        self.messages[QueueUrl] = [m for m in self.messages[QueueUrl] if m["ReceiptHandle"] != ReceiptHandle]


def test_two_pages_are_journaled_and_returned_as_durable_results(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'activity.sqlite3'}")
    metadata.create_all(engine, tables=[activity_events])
    queue = Queues()
    bridge = CatalogueBridge(engine=engine, client=queue, request_url=REQUEST, result_url=RESULT, now=lambda: NOW)
    def check(request):
        return {"snapshot_id": request["snapshot_id"], "style_offset": request["style_offset"],
                "style_count": 2, "variant_offset": 0, "row": {"product": "Shoe", "style_code": None,
                "link": "https://ca.feed.store.example.test/shoe", "listed_price": None}, "status": "unavailable",
                "reason": "No style code in the FEED snapshot.", "variants": [], "variants_id": None,
                "next_variant_offset": None, "total_variants": None}
    worker = CatalogueWorker(client=queue, request_url=REQUEST, result_url=RESULT, snapshot_directory=tmp_path,
                             load_token=lambda: None, check=lambda *a, **k: None, now=lambda: NOW,
                             bulk_check=check, bulk_journal=BulkPageJournal(tmp_path / "journal"))
    parent = uuid4().hex
    assert submit(bridge, owner="owner", request_id=parent, snapshot_id="a" * 64,
                  discount_percent="10")["status"] == "queued"
    for _ in range(2):
        assert worker.poll_once() == "completed"
        assert bridge.poll_once() == "completed"
    result = status(bridge, owner="owner", request_id=parent)
    assert result["status"] == "needs_review" and result["pages_completed"] == 2
    assert all(page["page"]["status"] == "unavailable" for page in result["pages"])
    assert status(bridge, owner="other", request_id=parent) is None


def test_journal_recovers_a_saved_page_without_a_second_provider_read(tmp_path):
    journal = BulkPageJournal(tmp_path / "journal")
    request = request_message(uuid4().hex, "a" * 64, 0, 0, 0, None, "0", now=NOW)
    assert journal.claim(request, now=NOW) is None
    original = result_message(request, error="unavailable", now=NOW)
    saved = journal.finish(request, original, now=NOW)
    assert journal.claim(request, now=NOW) == saved
    assert json.loads(saved)["error"] == "unavailable"


def test_journal_reports_uncertain_interrupted_read_without_repeating_it(tmp_path):
    journal = BulkPageJournal(tmp_path / "journal")
    request = request_message(uuid4().hex, "a" * 64, 0, 0, 0, None, "0", now=NOW)
    assert journal.claim(request, now=NOW) is None
    saved = journal.claim(request, now=NOW)
    assert json.loads(saved)["error"] == "uncertain"
    assert journal.claim(request, now=NOW) == saved


def test_protocol_rejects_changed_identity_cursor_and_oversize():
    request = request_message(uuid4().hex, "a" * 64, 0, 0, 0, None, "0", now=NOW)
    result = result_message(request, error="unavailable", now=NOW)
    changed = dict(request, snapshot_id="b" * 64)
    with pytest.raises(ValueError):
        parse_result(result, expected_request=changed, now=NOW)
    with pytest.raises(ValueError):
        parse_request(dict(request, variant_offset=4), now=NOW)
    with pytest.raises(ValueError):
        parse_request("x" * 4097, now=NOW)


def test_resume_after_page_saved_and_continuation_send_failed(tmp_path):
    class FailingQueues(Queues):
        fail_next_request = False
        def send_message(self, *, QueueUrl, MessageBody):
            if QueueUrl == REQUEST and self.fail_next_request:
                self.fail_next_request = False
                raise RuntimeError("offline")
            super().send_message(QueueUrl=QueueUrl, MessageBody=MessageBody)
    engine = create_engine(f"sqlite:///{tmp_path / 'activity.sqlite3'}")
    metadata.create_all(engine, tables=[activity_events])
    queue = FailingQueues()
    bridge = CatalogueBridge(engine=engine, client=queue, request_url=REQUEST, result_url=RESULT, now=lambda: NOW)
    def check(request):
        return {"snapshot_id": request["snapshot_id"], "style_offset": request["style_offset"], "style_count": 2,
                "variant_offset": 0, "row": {"product": None, "style_code": None, "link": None, "listed_price": None},
                "status": "unavailable", "reason": "No style code", "variants": [], "variants_id": None,
                "next_variant_offset": None, "total_variants": None}
    worker = CatalogueWorker(client=queue, request_url=REQUEST, result_url=RESULT, snapshot_directory=tmp_path,
                             load_token=lambda: None, check=lambda *a, **k: None, now=lambda: NOW,
                             bulk_check=check, bulk_journal=BulkPageJournal(tmp_path / "journal"))
    parent = uuid4().hex
    submit(bridge, owner="owner", request_id=parent, snapshot_id="a" * 64, discount_percent="0")
    worker.poll_once()
    queue.fail_next_request = True
    with pytest.raises(RuntimeError, match="offline"):
        bridge.poll_once()
    restarted = CatalogueBridge(engine=engine, client=queue, request_url=REQUEST, result_url=RESULT, now=lambda: NOW)
    assert restarted.poll_once() == "completed"
    assert len(queue.messages[REQUEST]) == 1
    worker.poll_once()
    restarted.poll_once()
    result = status(restarted, owner="owner", request_id=parent)
    assert result["status"] == "needs_review" and result["pages_completed"] == 2


def test_rehearsal_pc_returns_explicitly_synthetic_bulk_prices():
    from mobile_app.rehearsal_fakes import (FakePcWorkers, FakeQueues, FakeFeedSnapshot,
                                            CATALOGUE_REQUEST_URL, CATALOGUE_RESULT_URL)
    snapshot, queue = FakeFeedSnapshot(), FakeQueues()
    snapshot.publish()
    current = snapshot()
    request = request_message(uuid4().hex, current["snapshot_id"], 0, 0, 0, None, "10")
    from mobile_app.catalogue_bridge import encode
    queue.send_message(QueueUrl=CATALOGUE_REQUEST_URL, MessageBody=encode(request))
    worker = FakePcWorkers(queue, snapshot, catalogue_delay=0)
    worker._catalogue_once()
    message = queue.receive_message(QueueUrl=CATALOGUE_RESULT_URL, WaitTimeSeconds=0)["Messages"][0]
    result = parse_result(message["Body"], expected_request=request)
    assert result["page"]["reason"] == "Synthetic prices for rehearsal only."
    assert result["page"]["variants"][0]["lowest_ask"] == "200.00"
