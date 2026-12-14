"""application-owned, opt-in schedule for the existing business jobs.

This module never imports or starts a business service. A caller supplies job
callbacks, an atomic persistent slot claim, and an idempotent outcome sink
before calling ``start``. The production cutover must give it sole ownership
of each job; running the legacy schedules beside it would duplicate writes.

The in-memory retry queue handles a temporary outcome-sink error while this
process lives. A production claim adapter must persist started/completed state
and recover unresolved claims after a crash as "needs review" without rerunning
possibly completed writes. The sink must deduplicate by slot ID because a
successful write can have an ambiguous reply.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import threading
from typing import Callable, Mapping
from zoneinfo import ZoneInfo


TORONTO = ZoneInfo("America/Toronto")
UTC = timezone.utc
MAX_START_LAG = timedelta(minutes=5)
POLL_SECONDS = 30
MAX_SUMMARY_LENGTH = 240
MAX_DETAIL_LENGTH = 2000
JOB_NAMES = ("inventory_daily", "stockx_orders", "repricer_morning", "repricer_evening",
             "activity_digest")
DAILY_TIMES = {
    "inventory_daily": (8, 30),
    "activity_digest": (8, 45),
    "repricer_morning": (9, 0),
    "repricer_evening": (21, 0),
}
# Production only: a daily job still starts this late after its time when the
# app was busy with another job or restarting. Each window ends the same day.
CATCH_UP = {
    "inventory_daily": timedelta(hours=4),
    "activity_digest": timedelta(hours=4),
    "repricer_morning": timedelta(hours=3),
    "repricer_evening": timedelta(hours=2),
}


@dataclass(frozen=True)
class JobSlot:
    job_name: str
    slot_id: str
    due_at: datetime
    # True once the catch-up window has passed: recorded once, never run.
    missed: bool = False


@dataclass(frozen=True)
class JobOutcome:
    slot_id: str
    job_name: str
    status: str
    started_at: datetime
    finished_at: datetime
    error_type: str | None = None
    summary: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class JobResult:
    """A job adapter classifies and safely summarizes its domain result.

    Adapter-owned text must use approved, non-sensitive counts and statuses.
    Never pass provider error bodies, credentials, receipt data, or customer data.
    """

    status: str
    summary: str | None = None
    detail: str | None = None

    def __post_init__(self):
        if self.status not in {"succeeded", "failed", "skipped", "needs_review"}:
            raise ValueError("Unknown scheduled job result status.")
        for value, limit, field_name in (
            (self.summary, MAX_SUMMARY_LENGTH, "summary"),
            (self.detail, MAX_DETAIL_LENGTH, "detail"),
        ):
            if value is not None and (not isinstance(value, str) or not value.strip()
                                      or len(value) > limit or "\x00" in value):
                raise ValueError(f"Scheduled job {field_name} must be bounded nonempty text.")


def due_slots(now: datetime, *, max_start_lag: timedelta = MAX_START_LAG) -> tuple[JobSlot, ...]:
    """Return fresh deterministic slots; old missed runs are never caught up."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Schedule clock must be timezone-aware.")
    if max_start_lag <= timedelta(0) or max_start_lag >= timedelta(hours=3):
        raise ValueError("Start lag must be positive and shorter than the order-poll interval.")
    now_utc = now.astimezone(UTC)
    local = now_utc.astimezone(TORONTO)
    slots = []
    for name, (hour, minute) in DAILY_TIMES.items():
        due_local = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        due = due_local.astimezone(UTC)
        if due <= now_utc < due + max_start_lag:
            slots.append(JobSlot(name, f"{name}:{local.date().isoformat()}", due))

    # A stable UTC anchor gives each three-hour poll a cross-restart slot ID.
    poll_hour = now_utc.hour - now_utc.hour % 3
    poll_due = now_utc.replace(hour=poll_hour, minute=0, second=0, microsecond=0)
    if poll_due <= now_utc < poll_due + max_start_lag:
        slots.append(JobSlot("stockx_orders", f"stockx_orders:{poll_due.isoformat()}", poll_due))
    return tuple(sorted(slots, key=lambda slot: (slot.due_at, slot.job_name)))


def catch_up_daily_slots(now: datetime, *, last_claimed: Callable[[str], datetime | None]
                         ) -> tuple[JobSlot, ...]:
    """Today's daily slots: due ones within their catch-up window, and missed ones.

    A slot is missed when its window has passed and this job's latest saved
    claim is older than the slot. A job the app has never run reports nothing,
    so the first cutover day never reports slots the old owner ran.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Schedule clock must be timezone-aware.")
    now_utc = now.astimezone(UTC)
    local = now_utc.astimezone(TORONTO)
    slots = []
    for name, (hour, minute) in DAILY_TIMES.items():
        due = local.replace(hour=hour, minute=minute, second=0, microsecond=0).astimezone(UTC)
        if now_utc < due:
            continue
        slot_id = f"{name}:{local.date().isoformat()}"
        if now_utc < due + CATCH_UP[name]:
            slots.append(JobSlot(name, slot_id, due))
            continue
        last = last_claimed(name)
        if last is not None and last < due:
            slots.append(JobSlot(name, slot_id, due, missed=True))
    return tuple(sorted(slots, key=lambda slot: (slot.due_at, slot.job_name)))


def missed_summary(slot: JobSlot) -> str:
    when = slot.due_at.astimezone(TORONTO).strftime("%H:%M")
    return f"Missed {when}: the app was busy or offline."


class JobScheduler:
    """Serial job runner with explicit start and externally persisted slot claims.

    ``claim_slot`` must atomically return false for a previously claimed ID,
    including after a restart. ``outcome_sink`` must persist outcomes by that
    same ID. It receives only a safe exception class name, never raw exception
    text that may contain provider data or credentials. A failed sink call is
    retried before any new job, without rerunning the completed callback.
    """

    def __init__(
        self,
        callbacks: Mapping[str, Callable[[], JobResult]],
        *,
        claim_slot: Callable[[str], bool],
        outcome_sink: Callable[[JobOutcome], object],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        max_start_lag: timedelta = MAX_START_LAG,
        poll_seconds: float = POLL_SECONDS,
        enabled_jobs: frozenset[str] | set[str] | None = None,
        slot_provider: Callable[..., tuple[JobSlot, ...]] = due_slots,
    ):
        if set(callbacks) != set(JOB_NAMES) or not all(callable(callbacks[name]) for name in JOB_NAMES):
            raise ValueError("Supply exactly the five InventoryIQ scheduled jobs.")
        if not callable(claim_slot) or not callable(outcome_sink) or not callable(clock):
            raise ValueError("Supply slot claim, outcome sink, and clock callbacks.")
        if not callable(slot_provider):
            raise ValueError("Supply a schedule slot provider.")
        if poll_seconds <= 0:
            raise ValueError("Polling interval must be positive.")
        if enabled_jobs is None:
            enabled_jobs = frozenset(JOB_NAMES)
        if not isinstance(enabled_jobs, (set, frozenset)) or not enabled_jobs <= set(JOB_NAMES):
            raise ValueError("Enabled jobs must be a set of known InventoryIQ job names.")
        due_slots(datetime.now(UTC), max_start_lag=max_start_lag)
        self._callbacks = dict(callbacks)
        self._claim_slot = claim_slot
        self._outcome_sink = outcome_sink
        self._clock = clock
        self._max_start_lag = max_start_lag
        self._poll_seconds = poll_seconds
        self._enabled_jobs = frozenset(enabled_jobs)
        self._slot_provider = slot_provider
        self._tick_lock = threading.Lock()
        self._seen_slots: set[str] = set()
        self._pending_outcomes: deque[JobOutcome] = deque()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _flush_outcomes(self) -> tuple[JobOutcome, ...]:
        reported = []
        while self._pending_outcomes:
            outcome = self._pending_outcomes[0]
            self._outcome_sink(outcome)
            self._pending_outcomes.popleft()
            reported.append(outcome)
        return tuple(reported)

    def tick(self, now: datetime | None = None) -> tuple[JobOutcome, ...]:
        """Report pending outcomes, then run fresh slots. Concurrent ticks do nothing."""
        if not self._tick_lock.acquire(blocking=False):
            return ()
        try:
            outcomes = list(self._flush_outcomes())
            for slot in self._slot_provider(now or self._clock(), max_start_lag=self._max_start_lag):
                if (slot.job_name not in self._enabled_jobs or self._stop.is_set()
                        or slot.slot_id in self._seen_slots
                        or not self._claim_slot(slot.slot_id)):
                    continue
                self._seen_slots.add(slot.slot_id)
                started = self._clock().astimezone(UTC)
                status, error_type, summary, detail = "succeeded", None, None, None
                if slot.missed:
                    self._pending_outcomes.append(JobOutcome(
                        slot_id=slot.slot_id, job_name=slot.job_name, status="needs_review",
                        started_at=started, finished_at=started, summary=missed_summary(slot)))
                    outcomes.extend(self._flush_outcomes())
                    continue
                try:
                    result = self._callbacks[slot.job_name]()
                    if not isinstance(result, JobResult):
                        raise TypeError("Scheduled job adapter must return JobResult.")
                    status = result.status
                    summary, detail = result.summary, result.detail
                except Exception as exc:
                    status, error_type = "failed", type(exc).__name__
                outcome = JobOutcome(
                    slot_id=slot.slot_id,
                    job_name=slot.job_name,
                    status=status,
                    started_at=started,
                    finished_at=self._clock().astimezone(UTC),
                    error_type=error_type,
                    summary=summary,
                    detail=detail,
                )
                self._pending_outcomes.append(outcome)
                outcomes.extend(self._flush_outcomes())
            return tuple(outcomes)
        finally:
            self._tick_lock.release()

    def start(self) -> None:
        """Start the opt-in scheduler thread. Construction alone starts nothing."""
        if self._thread is not None:
            raise RuntimeError("Scheduler was already started.")
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="inventoryiq-jobs", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:
                # Do not print callback/provider exceptions or credentials.
                logging.getLogger(__name__).error("InventoryIQ schedule failed (%s)", type(exc).__name__)
            self._stop.wait(self._poll_seconds)

    @property
    def running(self) -> bool:
        """True only while this scheduler's thread is alive and not stopping."""
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    @property
    def enabled_jobs(self) -> frozenset[str]:
        return self._enabled_jobs

    def stop(self, *, timeout: float = 5) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            if self._thread.is_alive():
                raise RuntimeError("Scheduler did not stop before timeout.")
