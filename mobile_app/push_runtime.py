"""Opt-in background delivery for an explicitly injected isolated test outbox.

No factory, environment switch, transport, VAPID key, or business DB is loaded.
The caller supplies a test-bound PushDeliveryStore with a fake sender and the
same owner lock path for every dispatcher using that test database. Scope and
stopped-owner assertions are acknowledgements, not proof of isolation.
"""

import logging
import math
import threading

from mobile_app.job_runtime import _SchedulerOwner
from mobile_app.push_delivery import PushDeliveryStore


def _seconds(value, *, name, minimum, maximum):
    if (type(value) not in (int, float) or not math.isfinite(value)
            or not minimum <= value <= maximum):
        raise ValueError(f"{name} must be between {minimum} and {maximum} seconds.")
    return float(value)


class IsolatedPushRuntime:
    """One serial test dispatcher with bounded, interruptible polling.

    Each iteration attempts at most one delivery. Idle/store-error polling
    backs off, while per-delivery retry limits and due times remain owned by
    PushDeliveryStore. Unknown/accepted deliveries are never replayed. A store
    failure after sending leaves a durable claim until a new, confirmed owner
    recovers it; this loop never assumes that its own error means no send.
    """

    def __init__(self, *, store, owner_lock_path, scope,
                 previous_owner_stopped, enabled=False, poll_seconds=1,
                 max_backoff_seconds=30, shutdown_timeout=5):
        if scope != "isolated_test":
            raise ValueError("Push runtime is prepared for isolated_test scope only.")
        if type(enabled) is not bool:
            raise ValueError("Push runtime enablement must be an explicit boolean.")
        if previous_owner_stopped is not True:
            raise ValueError("Confirm the previous push dispatcher stopped before recovery.")
        if not isinstance(store, PushDeliveryStore) or not callable(getattr(store.sender, "send_action", None)):
            raise ValueError("Supply an owner-bound test outbox and injected fake sender.")
        if enabled and not store.enabled:
            raise ValueError("Enable the injected test outbox explicitly before dispatch.")
        self._poll_seconds = _seconds(poll_seconds, name="poll_seconds", minimum=0.01, maximum=60)
        self._max_backoff_seconds = _seconds(
            max_backoff_seconds, name="max_backoff_seconds", minimum=self._poll_seconds, maximum=300)
        self._shutdown_timeout = _seconds(
            shutdown_timeout, name="shutdown_timeout", minimum=0.01, maximum=60)
        self._store = store
        self._enabled = enabled
        self._owner = _SchedulerOwner(owner_lock_path)
        self._stop = threading.Event()
        self._thread = None
        self._used = False
        self.recovered_deliveries = 0
        self.last_status = "stopped" if enabled else "disabled"

    @property
    def outbox(self):
        """The explicit owner-bound outbox for transactional Activity wiring."""
        return self._store

    def start(self):
        """Recover only after taking ownership and confirming the old owner stopped."""
        if self._used:
            raise RuntimeError("Push runtime was already started.")
        if not self._enabled:
            self._used = True
            return
        self._owner.acquire()
        self._used = True
        try:
            self.recovered_deliveries = self._store.mark_interrupted_unknown(dispatcher_stopped=True)
            self._thread = threading.Thread(target=self._run, name="inventoryiq-test-push", daemon=True)
            self._thread.start()
        except BaseException:
            self._thread = None
            self._owner.close()
            raise

    def _run(self):
        delay = self._poll_seconds
        while not self._stop.is_set():
            try:
                self.last_status = self._store.dispatch_one()
            except Exception:
                # Never expose endpoint capabilities, database parameters, or
                # provider responses in logs. Leave any in-flight claim alone.
                self.last_status = "error"
                logging.getLogger(__name__).error("InventoryIQ test push dispatch failed.")
            if self.last_status not in {"idle", "error", "disabled"}:
                delay = self._poll_seconds
            if self._stop.wait(delay):
                break
            if self.last_status in {"idle", "error", "disabled"}:
                delay = min(delay * 2, self._max_backoff_seconds)

    def close(self):
        """Stop new claims and finish the current attempt before releasing ownership."""
        self._stop.set()
        if self._thread is None:
            return
        self._thread.join(timeout=self._shutdown_timeout)
        if self._thread.is_alive():
            # A sender may still be active. Keep ownership until a later close
            # succeeds or the process exits; never permit premature recovery.
            raise RuntimeError("Push dispatcher did not stop before timeout; ownership retained.")
        self._thread = None
        self._owner.close()
