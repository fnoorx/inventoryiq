"""Default-off PostgreSQL push dispatcher, separate from business job ownership.

No app entry point, VAPID secret, recipient or network sender is configured
here. Activation requires an already migrated database, explicit recipient,
approved sender and confirmation that any previous dispatcher has stopped.
"""

from __future__ import annotations

import logging
import threading

from sqlalchemy import text
from sqlalchemy.engine import Engine

from mobile_app.production_job_runtime import EXPECTED_REVISION, PostgresJobOwner
from mobile_app.push_delivery import PushDeliveryStore
from mobile_app.push_runtime import _seconds


PUSH_LOCK_ID = 0x4949515055534831


class PreparedProductionPushRuntime:
    """Deliver saved intents serially while holding a dedicated PG session lock.

    A crashed or uncertain send is marked unknown only after a new owner has
    confirmed the former dispatcher stopped. This runtime never replays those
    sends or infers delivery from provider acceptance.
    """

    def __init__(self, *, engine: Engine, store: PushDeliveryStore,
                 scope: str, previous_dispatcher_stopped: bool = False,
                 enabled: bool = False, poll_seconds: float = 1,
                 max_backoff_seconds: float = 30, shutdown_timeout: float = 5):
        if scope != "production_prepared" or type(enabled) is not bool:
            raise ValueError("Use explicit production_prepared scope and boolean enablement.")
        if enabled and previous_dispatcher_stopped is not True:
            raise ValueError("Confirm the former push dispatcher stopped before preparing delivery.")
        if not isinstance(store, PushDeliveryStore) or store.engine is not engine:
            raise ValueError("Use an owner-bound push outbox on the same PostgreSQL engine.")
        if enabled and not store.enabled:
            raise ValueError("Enable the injected push outbox explicitly before dispatch.")
        if enabled and not callable(getattr(store.sender, "send_action", None)):
            raise ValueError("Supply an explicit push sender before dispatch.")
        self._owner = PostgresJobOwner(engine, lock_id=PUSH_LOCK_ID)
        self._engine, self._store = engine, store
        self._enabled = enabled
        self._poll_seconds = _seconds(poll_seconds, name="poll_seconds", minimum=0.01, maximum=60)
        self._max_backoff_seconds = _seconds(
            max_backoff_seconds, name="max_backoff_seconds", minimum=self._poll_seconds, maximum=300)
        self._shutdown_timeout = _seconds(
            shutdown_timeout, name="shutdown_timeout", minimum=0.01, maximum=60)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._used = False
        self.recovered_deliveries = 0
        self.last_status = "disabled" if not enabled else "stopped"

    def _require_revision(self):
        with self._engine.connect() as connection:
            revisions = {row[0] for row in connection.execute(text("SELECT version_num FROM alembic_version"))}
        if revisions != {EXPECTED_REVISION}:
            raise RuntimeError("InventoryIQ push schema is not at the reviewed revision.")

    @property
    def outbox(self):
        """The explicit owner-bound outbox for transactional Activity wiring."""
        return self._store

    def start(self):
        if self._used:
            raise RuntimeError("InventoryIQ push dispatcher was already started.")
        if not self._enabled:
            raise RuntimeError("InventoryIQ push delivery is disabled.")
        self._owner.acquire()
        self._used = True
        try:
            self._require_revision()
            self._owner.verify()
            self.recovered_deliveries = self._store.mark_interrupted_unknown(dispatcher_stopped=True)
            self._thread = threading.Thread(target=self._run, name="inventoryiq-push", daemon=True)
            self._thread.start()
        except BaseException:
            self._thread = None
            self._owner.close()
            raise

    def _run(self):
        delay = self._poll_seconds
        while not self._stop.is_set():
            try:
                self._owner.verify()
            except Exception:
                self.last_status = "owner_lost"
                logging.getLogger(__name__).error("InventoryIQ push owner was lost; delivery stopped.")
                self._stop.set()
                break
            try:
                self.last_status = self._store.dispatch_one()
            except Exception:
                # Provider exceptions can include endpoint capabilities.
                self.last_status = "error"
                logging.getLogger(__name__).error("InventoryIQ push delivery failed.")
            try:
                self._owner.verify()
            except Exception:
                self.last_status = "owner_lost"
                logging.getLogger(__name__).error("InventoryIQ push owner was lost; delivery stopped.")
                self._stop.set()
                break
            if self.last_status not in {"idle", "error", "disabled"}:
                delay = self._poll_seconds
            if self._stop.wait(delay):
                break
            if self.last_status in {"idle", "error", "disabled"}:
                delay = min(delay * 2, self._max_backoff_seconds)

    def close(self):
        self._stop.set()
        if self._thread is None:
            return
        self._thread.join(timeout=self._shutdown_timeout)
        if self._thread.is_alive():
            raise RuntimeError("Push dispatcher did not stop before timeout; ownership retained.")
        self._thread = None
        self._owner.close()
