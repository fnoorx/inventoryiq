"""Optional SQS bridge; the existing AWS main process is its sole result reader."""

from datetime import datetime, timezone
import os
import re
import threading
import time
from urllib.parse import urlsplit

from mobile_app.market import StockxSellerMarket
from mobile_app.market_protocol import encode_message, parse_result, request_message
from services.stockx_market_history import MarketHistoryError


def queue_url(value):
    try:
        parsed = urlsplit(value)
        parts = parsed.path.split("/")
        if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.port is not None
                or not parsed.hostname or not re.fullmatch(r"sqs\.[a-z]{2}(?:-[a-z]+)+-\d\.amazonaws\.com", parsed.hostname)
                or parsed.query or parsed.fragment or len(parts) != 3 or len(parts[1]) != 12 or not parts[1].isascii() or not parts[1].isdigit()
                or not parts[2] or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for char in parts[2])):
            raise ValueError
        return value
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Configure a dedicated standard SQS queue URL for the market worker.") from None


class SqsMarketBrowser:
    def __init__(self, client, request_queue, result_queue, *, timeout_seconds=25,
                 monotonic=time.monotonic, now=lambda: datetime.now(timezone.utc)):
        if type(timeout_seconds) not in {int, float} or not 5 <= timeout_seconds <= 25:
            raise ValueError("Market worker timeout must be between five and 25 seconds.")
        self.client = client
        self.request_queue, self.result_queue = queue_url(request_queue), queue_url(result_queue)
        if self.request_queue == self.result_queue:
            raise ValueError("Market requests and results require separate queues.")
        request_parts, result_parts = urlsplit(self.request_queue), urlsplit(self.result_queue)
        if request_parts.netloc != result_parts.netloc or request_parts.path.split("/")[1] != result_parts.path.split("/")[1]:
            raise ValueError("Market worker queues must share a region and account.")
        self.timeout_seconds, self.monotonic, self.now = timeout_seconds, monotonic, now
        self.lock = threading.Lock()

    def read(self, product, scope):
        return self._read(product, scope, self.timeout_seconds)

    def read_with_deadline(self, product, scope, deadline):
        # Leave two seconds for JSON validation and the gateway response.
        remaining = min(self.timeout_seconds, deadline - self.monotonic() - 2)
        if remaining < 5:
            raise MarketHistoryError("Seller market data did not fit within the request time limit. Retry shortly.")
        return self._read(product, scope, remaining)

    def _read(self, product, scope, timeout_seconds):
        if not self.lock.acquire(blocking=False):
            raise MarketHistoryError("The Seller View worker is busy. Retry shortly.")
        try:
            deadline = self.monotonic() + timeout_seconds
            request = request_message(product, scope, now=self.now(), ttl_seconds=int(timeout_seconds))
            self.client.send_message(QueueUrl=self.request_queue, MessageBody=encode_message(request))
            # The configured client has bounded connect/read timeouts and no
            # retries. Reserve their combined three seconds before each read.
            for _ in range(25):
                if deadline - self.monotonic() <= 3:
                    break
                response = self.client.receive_message(QueueUrl=self.result_queue, MaxNumberOfMessages=1,
                                                       WaitTimeSeconds=1, VisibilityTimeout=5)
                for message in response.get("Messages", []):
                    result = None
                    try:
                        result = parse_result(message.get("Body"), expected_request=request, now=self.now())
                    except MarketHistoryError:
                        pass  # Expired, malformed, or unrelated replies never become sales.
                    # This dedicated result queue has one serialized consumer;
                    # unmatched replies are stale, never another active caller.
                    receipt = message.get("ReceiptHandle")
                    if receipt and deadline - self.monotonic() > 3:
                        self.client.delete_message(QueueUrl=self.result_queue, ReceiptHandle=receipt)
                    if result is not None:
                        if deadline <= self.monotonic() or result["status"] != "ok":
                            raise MarketHistoryError("The local Seller View worker is unavailable. Keep Chrome and the worker running, then retry.")
                        return result["raw"]
            raise MarketHistoryError("The local Seller View worker did not answer in time. Keep Chrome and the worker running, then retry.")
        except MarketHistoryError:
            raise
        except Exception:
            raise MarketHistoryError("The Seller View worker could not be reached. Retry shortly.") from None
        finally:
            self.lock.release()

    def close(self):
        self.client.close()


class SqsSellerMarket(StockxSellerMarket):
    def __init__(self, browser):
        super().__init__(browser)
        self.lookup_lock = threading.Lock()

    def lookup(self, product, scope, *, deadline=None):
        # Do not stack multiple 25-second waits on Waitress threads behind the
        # shared validator/cache lock. A busy source fails promptly and safely.
        if not self.lookup_lock.acquire(blocking=False):
            raise MarketHistoryError("The Seller View worker is busy. Retry shortly.")
        try:
            return super().lookup(product, scope, deadline=deadline)
        finally:
            self.lookup_lock.release()


def configured_market():
    request_queue = os.getenv("PHONE_MARKET_REQUEST_QUEUE_URL", "").strip()
    result_queue = os.getenv("PHONE_MARKET_RESULT_QUEUE_URL", "").strip()
    if not request_queue and not result_queue:
        return None
    if not request_queue or not result_queue:
        raise ValueError("Configure both market worker queue URLs, or neither.")
    queue_url(request_queue)
    queue_url(result_queue)
    import boto3
    from botocore.config import Config
    client = boto3.client("sqs", region_name=os.getenv("AWS_REGION") or "ca-central-1",
                          config=Config(connect_timeout=1, read_timeout=2, retries={"max_attempts": 0}))
    return SqsSellerMarket(SqsMarketBrowser(client, request_queue, result_queue))
