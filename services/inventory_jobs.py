"""One inventory job at a time.

Every job that reads the Sheet and writes the database or the Sheet (the
sold-item sync, the daily sync, reconcile, backfill, listing and history
links, sale dates, ``purchase intake``, ``inventory delete``) runs under one process-wide lock, so
two of them can never interleave writes. Jobs run in worker threads, so the
lock is a thread lock. It is re-entrant: the daily sync holds it while it
calls backfill, reconcile and linking. A job that finds the lock taken waits
its turn; after ``JOB_WAIT_SECONDS`` it gives up and says which job is still
running.
"""

from __future__ import annotations

from contextlib import contextmanager
from functools import wraps
import threading

JOB_WAIT_SECONDS = 15 * 60

_lock = threading.RLock()
_running: str | None = None


class InventoryBusy(RuntimeError):
    """Another inventory job held the lock for too long."""


@contextmanager
def exclusive(job: str, wait_seconds: float | None = None):
    global _running
    if not _lock.acquire(timeout=JOB_WAIT_SECONDS if wait_seconds is None else wait_seconds):
        raise InventoryBusy(f"{_running or 'another inventory job'} is still running; try again shortly")
    outermost = _running is None
    if outermost:
        _running = job
    try:
        yield
    finally:
        if outermost:
            _running = None
        _lock.release()


def one_at_a_time(job: str):
    """Decorator: run the function under the inventory lock."""

    def decorate(function):
        @wraps(function)
        def wrapper(*args, **kwargs):
            with exclusive(job):
                return function(*args, **kwargs)

        return wrapper

    return decorate


def running_job() -> str | None:
    return _running
