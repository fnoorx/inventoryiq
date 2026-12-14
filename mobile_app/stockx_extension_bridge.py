"""Loopback handoff to the signed-in Chrome test profile's reader extension.

The extension reads only a verified StockX product page. This server accepts
requests only from the exact installed extension origin and never receives a
browser cookie, login token or arbitrary script.
"""

from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from threading import Event, Lock, Thread
from uuid import uuid4

from mobile_app.stockx_browser import product_page_url
from services.stockx_market_history import MarketHistoryError, _identifier


MAX_BODY_BYTES = 200_000
PORT = 8765
# Failure codes the extension may report with an empty result (see runner.js).
RUNNER_STAGES = frozenset({"tab", "redirect", "load-timeout", "identity", "query", "expired", "too-large"})
RUNNER_SILENT_SECONDS = 5  # The runner polls every second while its tab is alive.
RUNNER_CLAIM_SECONDS = 2.5
RECOVERY_CHECK_SECONDS = 2
RECOVERY_RETRY_SECONDS = 15
RECOVERY_REARM_SECONDS = 60
TEST_EXTENSION_ID = "aaaaaaaaaaaaaaaabbbbbbbbbbbbbbbb"
TEST_PROFILE = "Profile 99"
log = logging.getLogger(__name__)


def extension_origin(extension_id):
    if not isinstance(extension_id, str) or not re.fullmatch(r"[a-p]{32}", extension_id):
        raise MarketHistoryError("Provide the installed InventoryIQ extension ID from Chrome.")
    return "chrome-extension://" + extension_id


def _windows_runner_launcher(extension_id):
    """Only open the installed reader in the owner's existing system Chrome profile."""
    if sys.platform != "win32" or extension_id != TEST_EXTENSION_ID:
        return None
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data or not (Path(local_app_data) / "Google/Chrome/User Data" / TEST_PROFILE / "Preferences").is_file():
        return None
    for name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(name)
        if not root:
            continue
        chrome = Path(root) / "Google/Chrome/Application/chrome.exe"
        if chrome.is_file():
            break
    else:
        return None
    command = [str(chrome), "--profile-directory=" + TEST_PROFILE, extension_origin(extension_id) + "/runner.html?recover=1"]

    def launch():
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    return launch


class ExtensionStockxBrowser:
    """Match LocalChromeStockxBrowser.read for the existing SQS market worker."""

    def __init__(self, *, extension_id, clock=None, port=PORT):
        self.origin = extension_origin(extension_id)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.port = port
        self.lock = Lock()
        self.pending = None
        self.server = None
        self.thread = None
        self.launch_runner = _windows_runner_launcher(extension_id) if port == PORT else None
        self.monitor = None
        self.monitor_stop = Event()
        self.recovery_attempts = 0
        self.last_recovery = float("-inf")
        # Sanitized stage trace: times and reason codes only, never product data.
        self.last_poll = None
        self.last_poll_at = None
        self.last_rejected = None

    def _note_rejected(self, reason):
        with self.lock:
            self.last_rejected = (time.monotonic(), reason)

    def open(self):
        if self.server is not None:
            return
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass  # Do not log product IDs, browser responses or provider data.

            def _allowed(self):
                return self._rejection() is None

            def _rejection(self):
                origin = self.headers.get("Origin")
                if self.headers.get("X-InventoryIQ-Extension-ID") != bridge.origin.removeprefix("chrome-extension://"):
                    return "extension-id-header"
                if origin is None:
                    return "origin-absent"
                return None if origin == bridge.origin else "origin-mismatch"

            def _respond(self, status, body=b""):
                self.send_response(status)
                if self._allowed():
                    self.send_header("Access-Control-Allow-Origin", bridge.origin)
                    self.send_header("Vary", "Origin")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_OPTIONS(self):
                if self.headers.get("Origin") != bridge.origin or self.path not in {"/next", "/result"}:
                    return self._respond(403)
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", bridge.origin)
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-InventoryIQ-Extension-ID")
                self.send_header("Access-Control-Max-Age", "600")
                self.send_header("Vary", "Origin")
                self.end_headers()

            def do_GET(self):
                reason = self._rejection() or (None if self.path == "/next" else "path")
                # Chrome omits Origin on an extension page's GET to a host it has
                # permission for. A web page can send the custom ID header only
                # after a preflight carrying its Origin, which OPTIONS rejects, so
                # an absent Origin with the exact ID header is still the extension.
                # Results (POST) always carry Origin and keep the exact check.
                if reason == "origin-absent" and self.path == "/next":
                    reason = None
                if reason is not None:
                    bridge._note_rejected("poll:" + reason)
                    return self._respond(403)
                with bridge.lock:
                    now = time.monotonic()
                    bridge.last_poll = now
                    bridge.last_poll_at = bridge.clock()
                    bridge.recovery_attempts = 0
                    pending = bridge.pending
                    job = None
                    if (pending and pending["claimed"] is None and now < pending["claim_by"]
                            and pending["job"]["deadline_ms"] > int(bridge.clock().timestamp() * 1000)):
                        job = pending["job"]
                        pending["claimed"] = now
                        pending["claimed_event"].set()
                return self._respond(200, json.dumps(job).encode("utf-8")) if job else self._respond(204)

            def do_POST(self):
                reason = (self._rejection() or (None if self.path == "/result" else "path")
                          or (None if self.headers.get("Content-Type") == "application/json" else "content-type"))
                if reason is not None:
                    bridge._note_rejected("result:" + reason)
                    return self._respond(403)
                try:
                    length = int(self.headers.get("Content-Length", ""))
                    if not 0 < length <= MAX_BODY_BYTES:
                        raise ValueError
                    body = json.loads(self.rfile.read(length))
                    if not isinstance(body, dict) or set(body) not in ({"job_id", "raw"}, {"job_id", "raw", "stage"}):
                        raise ValueError
                    if body["raw"] is not None and not isinstance(body["raw"], dict):
                        raise ValueError
                    if "stage" in body and (body["raw"] is not None or body["stage"] not in RUNNER_STAGES):
                        raise ValueError
                except (ValueError, TypeError):
                    bridge._note_rejected("result:body")
                    return self._respond(400)
                with bridge.lock:
                    pending = bridge.pending
                    if pending is None or body["job_id"] != pending["job"]["job_id"] or pending["event"].is_set():
                        bridge.last_rejected = (time.monotonic(), "result:stale-job")
                        return self._respond(409)
                    pending["raw"] = body["raw"]
                    pending["stage"] = body.get("stage")
                    pending["event"].set()
                return self._respond(204)

        try:
            server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        except OSError:
            raise MarketHistoryError("The local Chrome reader port is unavailable; close another worker and retry.") from None
        server.daemon_threads = True
        self.server = server
        self.thread = Thread(target=server.serve_forever, name="inventoryiq-stockx-loopback", daemon=True)
        self.thread.start()
        if self.launch_runner is not None:
            self.monitor_stop.clear()
            self.monitor = Thread(target=self._monitor_runner, name="inventoryiq-stockx-recovery", daemon=True)
            self.monitor.start()

    def _monitor_runner(self):
        if self.monitor_stop.wait(RUNNER_SILENT_SECONDS):
            return  # Give Chrome a chance to restore an already open tab at startup.
        previous_tick = self.clock()
        while not self.monitor_stop.is_set():
            tick = self.clock()
            # Re-arm an exhausted recovery after sleep, even when the platform's
            # monotonic clock did not count the time spent suspended.
            woke = (tick - previous_tick).total_seconds() >= RECOVERY_RETRY_SECONDS
            if not woke or not self.monitor_stop.wait(RECOVERY_CHECK_SECONDS):
                self._recover_runner(woke=woke)
            previous_tick = self.clock()
            self.monitor_stop.wait(RECOVERY_CHECK_SECONDS)

    def _runner_silent(self, now):
        return (self.last_poll is None or now - self.last_poll >= RUNNER_SILENT_SECONDS
                or (self.clock() - self.last_poll_at).total_seconds() >= RUNNER_SILENT_SECONDS)

    def _recover_runner(self, *, woke=False):
        with self.lock:
            now = time.monotonic()
            if woke:
                self.recovery_attempts = 0
                self.last_recovery = float("-inf")
            if (self.monitor_stop.is_set()
                    or (self.pending and self.pending["claimed"] is not None)
                    or not self._runner_silent(now)
                    or self.recovery_attempts >= 2
                    or now - self.last_recovery < RECOVERY_RETRY_SECONDS):
                return
            self.recovery_attempts += 1
            self.last_recovery = now
            try:
                self.launch_runner()
            except OSError:
                log.warning("Chrome reader recovery could not open the installed test profile.")
            else:
                log.info("Chrome reader recovery requested the installed runner tab.")

    def read_with_deadline(self, product, scope, deadline):
        remaining = min(25.0, deadline - time.monotonic())
        return self.read(product, scope, deadline=self.clock() + timedelta(seconds=remaining))

    def read(self, product, scope, *, deadline=None):
        if scope not in {"product", "size"}:
            raise MarketHistoryError("Choose product or size market data.")
        product_id = _identifier(product.get("product_id"))
        variant_id = _identifier(product.get("variant_id")) if scope == "size" else None
        url = product_page_url(product.get("stockx_url"))
        deadline = deadline or self.clock() + timedelta(seconds=25)
        if not isinstance(deadline, datetime) or deadline.tzinfo is None or deadline.utcoffset() is None:
            raise MarketHistoryError("A market request needs an aware deadline.")
        remaining = (deadline - self.clock()).total_seconds() - 1.5
        if remaining <= 0:
            raise MarketHistoryError("The market request expired before Chrome could read it.")
        self.open()
        started = time.monotonic()
        remaining = (deadline - self.clock()).total_seconds() - 1.5
        if remaining <= 0:
            raise MarketHistoryError("The market request expired before Chrome could read it.")
        claim_wait = min(remaining, RUNNER_CLAIM_SECONDS)
        pending = {"job": {"job_id": str(uuid4()), "url": url,
                           "product_id": product_id, "variant_id": variant_id,
                           "deadline_ms": int(deadline.timestamp() * 1000)},
                   "event": Event(), "raw": None, "claimed": None, "stage": None,
                   "claim_by": started + claim_wait, "claimed_event": Event()}
        with self.lock:
            if self.pending is not None:
                raise MarketHistoryError("The local Chrome reader is busy.")
            if self.recovery_attempts >= 2 and started - self.last_recovery >= RECOVERY_REARM_SECONDS:
                self.recovery_attempts = 0
            self.pending = pending
        try:
            pending["claimed_event"].wait(pending["claim_by"] - time.monotonic())
            if pending["claimed"] is None:
                raise MarketHistoryError(self._failure(pending, started))
            if not pending["event"].wait(started + remaining - time.monotonic()) or pending["raw"] is None:
                raise MarketHistoryError(self._failure(pending, started))
            log.info("Chrome reader returned a market response for validation.")
            return pending["raw"]
        finally:
            with self.lock:
                if self.pending is pending:
                    self.pending = None

    def _failure(self, pending, started):
        """Name the stage that stopped this read; log only codes and seconds."""
        with self.lock:
            now, rejected = time.monotonic(), self.last_rejected
            runner_silent = self._runner_silent(now)
            claimed, answered, runner_stage = pending["claimed"], pending["event"].is_set(), pending["stage"]
        recent_rejection = rejected[1] if rejected and rejected[0] >= started - RUNNER_SILENT_SECONDS else None
        if claimed is not None and answered:
            stage, message = "no-data:" + (runner_stage or "unreported"), "Chrome could not read Seller View for this product. Check the reader tab and StockX sign-in, then retry."
        elif claimed is not None:
            stage, message = "no-result", "The Chrome reader took the request but did not return Seller View in time."
        elif recent_rejection:
            stage, message = "rejected:" + recent_rejection, "The local worker rejected the Chrome reader. Reload the InventoryIQ extension, then retry."
        elif runner_silent:
            stage, message = "runner-offline", "Open the InventoryIQ StockX reader tab in the Chrome test profile, then retry."
            if self.launch_runner is not None:
                message = "The StockX reader is offline. Retry shortly or open its tab in the Chrome test profile."
        else:
            stage, message = "not-claimed", "The Chrome reader did not pick up the request in time."
        claim_delay = round(claimed - started, 1) if claimed is not None else None
        log.warning("Chrome reader failed at stage %s (claimed after %s s, waited %.1f s).", stage, claim_delay, now - started)
        return message

    def close(self):
        self.monitor_stop.set()
        if self.monitor is not None:
            self.monitor.join(timeout=2)
            self.monitor = None
        with self.lock:
            if self.pending is not None:
                self.pending["claimed_event"].set()
                self.pending["event"].set()
                self.pending = None
        server, self.server = self.server, None
        if server is not None:
            server.shutdown()
            server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=2)
            self.thread = None
