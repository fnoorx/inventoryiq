"""Dynamic, single-owner delivery for explicitly registered devices."""
from datetime import datetime, timezone
import logging
import threading

from sqlalchemy import select, update

from mobile_app.production_job_runtime import PostgresJobOwner
from mobile_app.production_push_runtime import PUSH_LOCK_ID, PreparedProductionPushRuntime
from mobile_app.push_delivery import PushDeliveryStore, enqueue_activity_push
from mobile_app.push_runtime import _seconds
from services.database_tables import push_deliveries, push_subscriptions


def _active_devices(connection):
    rows = connection.execute(select(push_subscriptions.c.owner, push_subscriptions.c.endpoint).where(
        push_subscriptions.c.active.is_(True))).all()
    owners = {row.owner for row in rows}
    if len(owners) != 1:
        return None, frozenset()
    return owners.pop(), frozenset(row.endpoint for row in rows)


def enqueue_registered_activity(connection, event):
    """Resolve the owner in the event transaction; ambiguous ownership fails closed."""
    owner, endpoints = _active_devices(connection)
    if owner is not None and endpoints:
        enqueue_activity_push(connection, event_id=event["id"], owner=owner, routine_enabled=True)


class RegisteredDevicePushRuntime(PreparedProductionPushRuntime):
    """Own one dispatcher while resolving current registrations for every cycle."""

    def __init__(self, *, engine, sender, previous_dispatcher_stopped,
                 poll_seconds=1, max_backoff_seconds=30, shutdown_timeout=5):
        if previous_dispatcher_stopped is not True or not callable(getattr(sender, "send_action", None)):
            raise ValueError("A stopped former dispatcher and an explicit sender are required.")
        self._owner = PostgresJobOwner(engine, lock_id=PUSH_LOCK_ID)
        self._engine, self._sender = engine, sender
        self._poll_seconds = _seconds(poll_seconds, name="poll_seconds", minimum=0.01, maximum=60)
        self._max_backoff_seconds = _seconds(max_backoff_seconds, name="max_backoff_seconds",
                                             minimum=self._poll_seconds, maximum=300)
        self._shutdown_timeout = _seconds(shutdown_timeout, name="shutdown_timeout", minimum=0.01, maximum=60)
        self._stop = threading.Event()
        self._thread = None
        self._used = False
        self._hook_installed = False
        self.recovered_deliveries = 0
        self.last_status = "stopped"

    @property
    def engine(self):
        return self._engine

    @property
    def outbox(self):
        return None

    def start(self):
        if self._used:
            raise RuntimeError("InventoryIQ push dispatcher was already started.")
        self._owner.acquire()
        self._used = True
        try:
            self._require_revision()
            self._owner.verify()
            if getattr(self._engine, "_inventoryiq_activity_push", None) is not None:
                raise RuntimeError("An Activity push hook is already installed on this engine.")
            with self._engine.begin() as connection:
                self.recovered_deliveries = connection.execute(update(push_deliveries).where(
                    push_deliveries.c.state == "sending").values(
                        state="unknown", updated_at=datetime.now(timezone.utc).isoformat(timespec="microseconds"))).rowcount
            self._engine._inventoryiq_activity_push = enqueue_registered_activity
            self._hook_installed = True
            self._thread = threading.Thread(target=self._run, name="inventoryiq-push", daemon=True)
            self._thread.start()
        except BaseException:
            self._unbind()
            self._thread = None
            self._owner.close()
            raise

    def _unbind(self):
        if (self._hook_installed and
                getattr(self._engine, "_inventoryiq_activity_push", None) is enqueue_registered_activity):
            del self._engine._inventoryiq_activity_push
        self._hook_installed = False

    def _dispatch_one(self):
        with self._engine.connect() as connection:
            owner, endpoints = _active_devices(connection)
        if owner is None or not endpoints:
            return "idle"
        return PushDeliveryStore(self._engine, owner=owner, sender=self._sender, enabled=True,
                                 routine_enabled=True, approved_endpoints=endpoints).dispatch_one()

    def _run(self):
        delay = self._poll_seconds
        while not self._stop.is_set():
            try:
                self._owner.verify()
            except Exception:
                self.last_status = "owner_lost"
                self._unbind()
                self._stop.set()
                logging.getLogger(__name__).error("InventoryIQ push owner was lost; delivery stopped.")
                break
            try:
                self.last_status = self._dispatch_one()
            except Exception:
                self.last_status = "error"
                logging.getLogger(__name__).error("InventoryIQ push delivery failed.")
            try:
                self._owner.verify()
            except Exception:
                self.last_status = "owner_lost"
                self._unbind()
                self._stop.set()
                logging.getLogger(__name__).error("InventoryIQ push owner was lost; delivery stopped.")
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
        self._unbind()
        self._owner.close()
