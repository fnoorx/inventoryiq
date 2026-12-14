"""Explicitly started home-PC consumer for read-only Seller View requests."""

from datetime import datetime, timezone
import re
from urllib.parse import urlsplit

from mobile_app.market import timestamp
from mobile_app.market_protocol import encode_message, parse_request, result_message
from services.stockx_market_history import MarketHistoryError


def queue_urls(request_url, result_url, *, region="ca-central-1"):
    """Queue destinations are local configuration, never supplied by messages."""
    try:
        accounts = []
        for value in (request_url, result_url):
            url = urlsplit(value)
            if (url.scheme != "https" or url.netloc != f"sqs.{region}.amazonaws.com"
                    or url.query or url.fragment
                    or not re.fullmatch(r"/[0-9]{12}/[A-Za-z0-9_-]{1,80}", url.path)):
                raise ValueError
            accounts.append(url.path.split("/")[1])
        if request_url == result_url or accounts[0] != accounts[1]:
            raise ValueError
        return request_url, result_url
    except (ValueError, TypeError, AttributeError):
        raise MarketHistoryError("Configure two distinct regional market queues in the same AWS account.") from None


def create_queue_client(*, profile, request_url, result_url, region="ca-central-1"):
    """Use the dedicated SDK profile without exporting its credentials."""
    queue_urls(request_url, result_url, region=region)
    if not isinstance(profile, str) or not profile.strip():
        raise MarketHistoryError("A dedicated limited market-worker AWS profile is required.")
    try:
        import boto3
        from botocore.config import Config
        session = boto3.Session(profile_name=profile, region_name=region)
        config = Config(connect_timeout=3, read_timeout=25, retries={"total_max_attempts": 1})
        identity = session.client("sts", config=config).get_caller_identity()
        account = urlsplit(request_url).path.split("/")[1]
        if (identity.get("Arn") != f"arn:aws:iam::{account}:user/inventory-iq-market-worker"
                or identity.get("Account") != account):
            raise ValueError
        return session.client("sqs", config=config)
    except Exception:
        raise MarketHistoryError(
            "Use a current dedicated limited AWS login for the configured market queues; account root is refused.") from None


class MarketWorker:
    """At-least-once queue handling, with bounded in-memory duplicate protection.

    Send a result before acknowledging its request. On uncertain send/delete,
    reuse the result for that exact request while it remains unexpired.
    """

    def __init__(self, *, client, request_queue_url, result_queue_url, browser, clock=None):
        self.request_url, self.result_url = queue_urls(request_queue_url, result_queue_url)
        self.client = client
        self.browser = browser
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.completed = {}

    def poll_once(self):
        try:
            response = self.client.receive_message(QueueUrl=self.request_url, MaxNumberOfMessages=1,
                                                   WaitTimeSeconds=20, VisibilityTimeout=40)
            messages = response.get("Messages", [])
            if not messages:
                return "idle"
            if not isinstance(messages, list) or len(messages) != 1 or not isinstance(messages[0], dict):
                raise ValueError
            message = messages[0]
            receipt = message.get("ReceiptHandle")
            if not isinstance(receipt, str) or not receipt:
                raise ValueError
        except Exception:
            raise MarketHistoryError("The market request queue could not be read.") from None
        try:
            request = parse_request(message.get("Body"), now=self.clock())
        except (MarketHistoryError, TypeError, ValueError):
            self._delete(receipt)
            return "discarded"

        now = self.clock()
        self.completed = {key: value for key, value in self.completed.items() if value[0] > now}
        fingerprint = encode_message(request)
        cached = self.completed.get(request["request_id"])
        if cached is not None:
            if cached[1] != fingerprint:
                self._delete(receipt)
                return "discarded"
            body, status = cached[2], cached[3]
        else:
            try:
                raw = self.browser.read(request["product"], request["scope"],
                                        deadline=timestamp(request["expires_at"]))
                result = result_message(request, raw=raw, now=self.clock())
                body = encode_message(result)
            except Exception:
                try:
                    result = result_message(request, now=self.clock())
                    body = encode_message(result)
                except (MarketHistoryError, ValueError, TypeError):
                    self._delete(receipt)
                    return "expired"
            status = result["status"]
            self.completed[request["request_id"]] = (timestamp(request["expires_at"]), fingerprint, body, status)
            while len(self.completed) > 128:
                self.completed.pop(next(iter(self.completed)))

        if timestamp(request["expires_at"]) <= self.clock():
            self._delete(receipt)
            return "expired"
        try:
            self.client.send_message(QueueUrl=self.result_url, MessageBody=body)
        except Exception:
            # Leave request unacknowledged. A redelivery can reuse the bounded
            # cache without making another marketplace request.
            raise MarketHistoryError("The market result could not be queued; its request was not acknowledged.") from None
        self._delete(receipt)
        return "completed" if status == "ok" else "unavailable"

    def _delete(self, receipt):
        try:
            self.client.delete_message(QueueUrl=self.request_url, ReceiptHandle=receipt)
        except Exception:
            raise MarketHistoryError("The market request could not be acknowledged safely.") from None
