from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from mobile_app.market_protocol import encode_message, request_message
from mobile_app.market_worker import MarketWorker, create_queue_client, queue_urls
from services.stockx_market_history import MarketHistoryError
from tests.mobile_app.test_market import PRODUCT, raw_market


NOW = datetime(2026, 11, 3, 12, tzinfo=timezone.utc)
REQUEST_URL = "https://sqs.ca-central-1.amazonaws.com/123456789012/market-requests"
RESULT_URL = "https://sqs.ca-central-1.amazonaws.com/123456789012/market-results"


class Queue:
    def __init__(self, messages):
        self.messages = list(messages)
        self.calls = []
        self.fail_send = self.fail_delete = False

    def receive_message(self, **kwargs):
        self.calls.append(("receive", kwargs))
        return {"Messages": [self.messages.pop(0)]} if self.messages else {}

    def send_message(self, **kwargs):
        self.calls.append(("send", kwargs))
        if self.fail_send:
            raise RuntimeError("synthetic-private-detail")
        return {"MessageId": "synthetic"}

    def delete_message(self, **kwargs):
        self.calls.append(("delete", kwargs))
        if self.fail_delete:
            raise RuntimeError("synthetic-private-detail")


def setup_worker(*, body=None, raw=None, browser_error=False):
    clock = SimpleNamespace(now=NOW)
    request = request_message(PRODUCT, "size", now=NOW)
    message = {"ReceiptHandle": "synthetic-receipt", "Body": body if body is not None else encode_message(request)}
    client = Queue([message])
    reads = []
    def read(product, scope, deadline):
        reads.append((product, scope, deadline))
        if browser_error:
            raise RuntimeError("synthetic-private-detail")
        value = deepcopy(raw if raw is not None else raw_market())
        value["fetched_at"] = clock.now.isoformat()
        return value
    worker = MarketWorker(client=client, request_queue_url=REQUEST_URL, result_queue_url=RESULT_URL,
                          browser=SimpleNamespace(read=read), clock=lambda: clock.now)
    return worker, client, reads, clock, message


def test_only_verified_sales_are_published_before_request_acknowledgement():
    worker, client, reads, _, _ = setup_worker()
    assert worker.poll_once() == "completed"
    assert [call[0] for call in client.calls] == ["receive", "send", "delete"]
    assert client.calls[0][1] == {"QueueUrl": REQUEST_URL, "MaxNumberOfMessages": 1,
                                 "WaitTimeSeconds": 20, "VisibilityTimeout": 40}
    body = json.loads(client.calls[1][1]["MessageBody"])
    assert body["status"] == "ok" and body["raw"]["replies"][1]["status"] == 200
    assert reads[0][2] == NOW + timedelta(seconds=25)
    assert worker.poll_once() == "idle"


@pytest.mark.parametrize("body", ["not-json", "{}", "[]", "x" * 200001,
    json.dumps({"url": "https://evil.test", "script": "private"})],
    ids=["not-json", "empty-object", "array", "oversized", "untrusted-script"])
def test_invalid_messages_never_drive_the_browser(body):
    worker, client, reads, _, _ = setup_worker(body=body)
    assert worker.poll_once() == "discarded"
    assert not reads and [call[0] for call in client.calls] == ["receive", "delete"]


def test_expired_request_is_discarded_without_browser_or_fake_zero():
    worker, client, reads, clock, _ = setup_worker()
    clock.now += timedelta(seconds=26)
    assert worker.poll_once() == "discarded"
    assert not reads and not any(call[0] == "send" for call in client.calls)


def test_browser_errors_and_image_only_success_are_unavailable_and_sanitized():
    for error in (True, False):
        raw = raw_market()
        raw["replies"][1].update(status=403, text="synthetic-private-detail")
        worker, client, reads, _, _ = setup_worker(browser_error=error, raw=raw)
        assert worker.poll_once() == "unavailable"
        body = client.calls[1][1]["MessageBody"]
        assert json.loads(body)["raw"] is None and "synthetic-private-detail" not in body
        assert len(reads) == 1


def test_result_identity_and_missing_money_cannot_escape_shared_validator():
    raw = raw_market()
    payload = json.loads(raw["replies"][1]["text"])
    payload["data"]["variant"]["market"]["sales"]["edges"][0]["node"]["amount"] = None
    raw["replies"][1]["text"] = json.dumps(payload)
    worker, client, _, _, _ = setup_worker(raw=raw)
    assert worker.poll_once() == "unavailable"
    assert json.loads(client.calls[1][1]["MessageBody"])["raw"] is None


@pytest.mark.parametrize("stage", ["send", "delete"])
def test_uncertain_delivery_reuses_exact_result_without_another_market_read(stage):
    worker, client, reads, _, message = setup_worker()
    setattr(client, "fail_" + stage, True)
    with pytest.raises(MarketHistoryError) as error:
        worker.poll_once()
    assert "synthetic-private-detail" not in str(error.value)
    if stage == "send":
        assert not any(call[0] == "delete" for call in client.calls)
    setattr(client, "fail_" + stage, False)
    client.messages.append(message)
    assert worker.poll_once() == "completed"
    assert len(reads) == 1
    sends = [call[1]["MessageBody"] for call in client.calls if call[0] == "send"]
    assert sends[0] == sends[1]


def test_same_request_id_with_changed_context_is_not_reprocessed():
    worker, client, reads, _, message = setup_worker()
    assert worker.poll_once() == "completed"
    changed = json.loads(message["Body"])
    changed["product"]["variant_value"] = "10W"
    client.messages.append({**message, "Body": encode_message(changed)})
    assert worker.poll_once() == "discarded" and len(reads) == 1


def test_slow_read_cannot_send_an_expired_result():
    worker, client, reads, clock, _ = setup_worker()
    original = worker.browser.read
    def delayed(*args, **kwargs):
        clock.now += timedelta(seconds=26)
        return original(*args, **kwargs)
    worker.browser.read = delayed
    assert worker.poll_once() == "expired"
    assert not any(call[0] == "send" for call in client.calls)


@pytest.mark.parametrize("request_url,result_url", [
    (REQUEST_URL, REQUEST_URL), ("https://evil.test/123456789012/market", RESULT_URL),
    (REQUEST_URL, RESULT_URL.replace("123456789012", "999999999999")),
    (REQUEST_URL + "?token=private", RESULT_URL),
    (REQUEST_URL.replace("https:", "http:"), RESULT_URL),
    (REQUEST_URL + ".fifo", RESULT_URL),
])
def test_unconfigured_cross_account_or_arbitrary_queue_urls_are_rejected(request_url, result_url):
    with pytest.raises(MarketHistoryError):
        queue_urls(request_url, result_url)


@pytest.mark.parametrize("identity", [
    {"Account": "123456789012", "Arn": "arn:aws:iam::123456789012:root"},
    {"Account": "999999999999", "Arn": "arn:aws:iam::999999999999:user/inventory-iq-home-worker"},
    {"Account": "123456789012", "Arn": "arn:aws:iam::123456789012:user/administrator"},
])
def test_worker_refuses_root_and_other_account_before_sqs_client(monkeypatch, identity):
    import boto3
    calls = []
    def client(name, **kwargs):
        calls.append(name)
        return SimpleNamespace(get_caller_identity=lambda: identity)
    monkeypatch.setattr(boto3, "Session", lambda **kwargs: SimpleNamespace(client=client))
    with pytest.raises(MarketHistoryError):
        create_queue_client(profile="limited-worker", request_url=REQUEST_URL, result_url=RESULT_URL)
    assert calls == ["sts"]


def test_exact_dedicated_profile_and_identity_use_sdk_without_credentials_export(monkeypatch):
    import boto3
    from services import worker_tokens
    monkeypatch.setattr(worker_tokens, "login_credentials", lambda **kwargs: pytest.fail("no credentials export"))
    calls = []
    profile_arguments = []
    queue = object()
    def client(name, **kwargs):
        calls.append((name, kwargs))
        return SimpleNamespace(get_caller_identity=lambda: {
            "Account": "123456789012", "Arn": "arn:aws:iam::123456789012:user/inventory-iq-market-worker"
        }) if name == "sts" else queue
    def session(**kwargs):
        profile_arguments.append(kwargs)
        return SimpleNamespace(client=client)
    monkeypatch.setattr(boto3, "Session", session)
    assert create_queue_client(profile="limited-worker", request_url=REQUEST_URL, result_url=RESULT_URL) is queue
    assert profile_arguments == [{"profile_name": "limited-worker", "region_name": "ca-central-1"}]
    assert [name for name, _ in calls] == ["sts", "sqs"]
    assert calls[1][1]["config"].retries == {"total_max_attempts": 1}
