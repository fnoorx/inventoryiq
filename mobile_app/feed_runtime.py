"""Production composition for the app's "Run FEED scan" button.

The bridge is built only when both queue URLs are configured; a missing or
partial setting leaves FEED disabled (the routes are not registered, so the
Research page hides the control). The poller is a small daemon loop that keeps
calling the bridge's result-queue reader and its database-only sweep. It never
runs at import, never touches inventory, Sheets, StockX or the scraper, and an
error in one cycle is logged (type only, never message text) and counted.
"""

from __future__ import annotations

import logging
import os
import threading

from mobile_app.catalogue_bridge import queue_urls
from mobile_app.feed_trigger import FeedScanBridge


REQUEST_QUEUE_ENV = "PHONE_FEED_REQUEST_QUEUE_URL"
RESULT_QUEUE_ENV = "PHONE_FEED_RESULT_QUEUE_URL"
POLL_INTERVAL_SECONDS = 2.0
MAX_BACKOFF_SECONDS = 30.0
STOP_WAIT_SECONDS = 5.0
_log = logging.getLogger(__name__)


class _SqsClients:
    """Fast-failing sends for web requests; a longer read timeout for the 20 s result long poll."""

    def __init__(self, send, receive):
        self._send, self._receive = send, receive

    def send_message(self, **kwargs):
        return self._send.send_message(**kwargs)

    def receive_message(self, **kwargs):
        return self._receive.receive_message(**kwargs)

    def delete_message(self, **kwargs):
        return self._receive.delete_message(**kwargs)


def _sqs_clients():
    import boto3
    from botocore.config import Config

    region = os.getenv("AWS_REGION") or "ca-central-1"
    send = boto3.client("sqs", region_name=region, config=Config(
        connect_timeout=2, read_timeout=4, retries={"total_max_attempts": 1}))
    receive = boto3.client("sqs", region_name=region, config=Config(
        connect_timeout=3, read_timeout=25, retries={"total_max_attempts": 1}))
    return _SqsClients(send, receive)


def configured_feed_trigger(engine, *, environment=None, client_factory=None, now=None):
    """Return the real bridge, or None (FEED disabled) unless both queues are named validly."""
    environment = os.environ if environment is None else environment
    request_url = (environment.get(REQUEST_QUEUE_ENV) or "").strip()
    result_url = (environment.get(RESULT_QUEUE_ENV) or "").strip()
    if not request_url and not result_url:
        return None
    if not request_url or not result_url:
        _log.warning("FEED scan is disabled: set both %s and %s, or neither.", REQUEST_QUEUE_ENV, RESULT_QUEUE_ENV)
        return None
    try:
        queue_urls(request_url, result_url)
    except ValueError:
        _log.warning("FEED scan is disabled: the configured queue URLs are not valid regional queues.")
        return None
    client = (client_factory or _sqs_clients)()
    return FeedScanBridge(engine=engine, client=client, request_url=request_url, result_url=result_url, now=now)


class FeedScanPoller:
    """Keep calling ``bridge.sweep()`` and ``bridge.poll_once()`` until closed.

    ``bridge_type`` and ``thread_name`` let the catalogue poller reuse this loop.
    """

    bridge_type = FeedScanBridge
    thread_name = "inventoryiq-feed-poll"

    def __init__(self, bridge, *, interval=POLL_INTERVAL_SECONDS, max_backoff=MAX_BACKOFF_SECONDS):
        if not isinstance(bridge, self.bridge_type):
            raise ValueError("Supply the bridge to poll.")
        if not 0 < interval <= max_backoff:
            raise ValueError("Use a positive poll interval no longer than the backoff cap.")
        self.bridge, self.interval, self.max_backoff = bridge, float(interval), float(max_backoff)
        self.cycles = 0
        self.errors = 0
        self.last_error = None
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self._thread is not None:
            raise RuntimeError("The FEED scan poller was already started.")
        self._thread = threading.Thread(target=self._run, name=self.thread_name, daemon=True)
        self._thread.start()

    def _attempt(self, step):
        try:
            step()
            return True
        except Exception as exc:  # the app must keep serving whatever the queue or database does
            self.errors += 1
            self.last_error = type(exc).__name__
            _log.warning("FEED scan poller error (%s); errors so far: %d.", self.last_error, self.errors)
            return False

    def _run(self):
        failures = 0
        while not self._stop.is_set():
            # Sweep first so an unreadable queue never stops not-started/timeout outcomes.
            swept = self._attempt(self.bridge.sweep)
            polled = self._stop.is_set() or self._attempt(self.bridge.poll_once)
            self.cycles += 1
            failures = 0 if swept and polled else min(failures + 1, 5)
            delay = self.interval if failures == 0 else min(self.max_backoff, self.interval * 2 ** failures)
            if self._stop.wait(delay):
                break

    def close(self, timeout=STOP_WAIT_SECONDS):
        """Stop the loop. A receive in flight may finish later; it only touches saved Activity."""
        self._stop.set()
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout=timeout)
        if thread.is_alive():
            _log.warning("FEED scan poller is still finishing a queue read; it will stop on its own.")
            return False
        return True
