"""Opt-in lifecycle wiring for isolated jobs; no production services are loaded.

The caller supplies test-bound callbacks, a store and one shared lock path for
that store. The lock coordinates participating standalone processes only. The
previous scheduler does not participate, so its stopped state must be
confirmed separately before recovery or starting this runtime.
"""

from __future__ import annotations

import os
from pathlib import Path

from mobile_app.job_scheduler import JobScheduler


class _SchedulerOwner:
    """Keep an OS lock until shutdown; process death releases it automatically.

    Keep the file in place: deleting a locked file could let another process
    lock a different file at the same path. Every runtime for the same test
    store must use the same path.
    """

    def __init__(self, path):
        self.path = Path(path)
        self._file = None

    def acquire(self):
        if self._file is not None:
            raise RuntimeError("Scheduler ownership is already held.")
        handle = self.path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise RuntimeError("Another InventoryIQ scheduler owns this test store.") from None
        self._file = handle

    def close(self):
        if self._file is not None:
            # Closing also releases the OS lock without removing its file.
            self._file.close()
            self._file = None


class IsolatedJobRuntime:
    """Compose durable claims, crash reporting and one scheduler owner.

    Construction starts nothing. ``scope`` and ``previous_owner_stopped`` are
    deliberate caller acknowledgements, not proof that supplied dependencies
    are isolated. Bind the store to a separate test DB and jobs to fake/copied
    Sheets. This class has no production activation or real-service factory.
    """

    def __init__(self, callbacks, *, store, owner_lock_path, scope,
                 previous_owner_stopped, **scheduler_options):
        if scope != "isolated_test":
            raise ValueError("Scheduled runtime is prepared for isolated_test scope only.")
        if previous_owner_stopped is not True:
            raise ValueError("Confirm the previous application schedule owner is stopped.")
        self._store = store
        self._owner = _SchedulerOwner(owner_lock_path)
        self._scheduler = JobScheduler(
            callbacks, claim_slot=store.claim_slot, outcome_sink=store.finish,
            **scheduler_options,
        )
        self._started = False
        self._used = False
        self.recovered_slots = ()

    def start(self):
        if self._used:
            raise RuntimeError("Scheduled runtime was already started.")
        self._owner.acquire()
        self._used = True
        try:
            # Only after ownership and the explicit stopped-owner assertion.
            # Ambiguous external work becomes Activity needs_review, never a
            # replay of possibly completed business writes.
            self.recovered_slots = tuple(self._store.mark_unresolved_for_review(owner_stopped=True))
            self._started = True
            self._scheduler.start()
        except BaseException:
            if self._started:
                self.close()
            else:
                self._owner.close()
            raise

    def close(self):
        if not self._started:
            return
        # On timeout keep ownership: a callback may still be writing. The
        # caller must terminate/reconcile, rather than start another owner.
        self._scheduler.stop()
        try:
            # stop() prevents new slots; tick() retries only pending outcomes.
            self._scheduler.tick()
        finally:
            self._started = False
            self._owner.close()
