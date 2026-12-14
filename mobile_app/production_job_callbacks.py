"""Prepared standalone callbacks for the existing business jobs.

Building a plan calls no business service and starts no scheduler. The plan is
default-off and is not wired to the app or ECS. A reviewed handoff must stop
the old writer, keep its exact switches, and confirm the 180-minute order
cadence and saved-claim restart spacing chosen by the owner.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Callable, Mapping

from mobile_app.job_adapters import (
    activity_digest_result, daily_sync_result, guarded_live_repricer_result, order_sync_result, repricer_result,
)
from mobile_app.job_scheduler import JOB_NAMES, JobResult


@dataclass(frozen=True)
class BusinessJobServices:
    ensure_valid_token: Callable[[], object]
    daily_sync: Callable[[], object]
    order_sync: Callable[[], object]
    run_repricer: Callable[..., object]

    def __post_init__(self):
        if not all(callable(value) for value in (
                self.ensure_valid_token, self.daily_sync, self.order_sync, self.run_repricer)):
            raise ValueError("Supply all four existing business service callbacks.")


@dataclass(frozen=True)
class AppScheduledRepricer:
    """App-owned repricer slots driven by the saved Off/Ghost/Active mode.

    ``ghost(request_id)`` saves a pure Ghost run in ``log``; ``active(write_gate)``
    runs the existing guarded scheduled live run with the app gate. Supplying
    this replaces the REPRICER_LIVE_ENABLED environment gate; Active writes
    still need ``active_approved`` from the reviewed handoff.
    """
    controls: object
    log: object
    ghost: Callable[[str], object]
    active: Callable[[Callable[[], str | None]], object]
    active_approved: bool = False

    def __post_init__(self):
        from services.repricer_app import RepricerControls

        if not isinstance(self.controls, RepricerControls) or self.controls.log is not self.log:
            raise ValueError("Bind app repricer controls to the same repricer log.")
        if not callable(self.ghost) or not callable(self.active) or type(self.active_approved) is not bool:
            raise ValueError("Supply Ghost and Active callables and an explicit approval.")


def app_repricer_slot_result(app_repricer: AppScheduledRepricer, slot_id: str) -> JobResult:
    """Run one saved-mode slot and summarize it without provider text."""
    from services.repricer_app import run_scheduled_slot

    kind, value, held = run_scheduled_slot(
        slot_id, controls=app_repricer.controls, ghost=app_repricer.ghost,
        active=app_repricer.active, active_approved=app_repricer.active_approved)
    if kind == "off":
        return JobResult("skipped", summary="Repricer schedule is Off. Nothing was read or changed.")
    if kind == "active":
        return guarded_live_repricer_result(value)
    run = app_repricer.log.last_run_by_id(value)
    if run is None or run.status == "failed":
        return JobResult("failed", summary="Scheduled Ghost run failed. No inventory, Sheet or price changes.")
    if run.status != "completed":
        return JobResult("skipped", summary="Scheduled Ghost run was skipped. No changes were made.")
    rows = app_repricer.log.decisions(value)
    lowering = sum(row["action"] == "would_lower" for row in rows)
    flagged = sum(bool(row["flagged"]) for row in rows)
    summary = (f"Ghost report: {len(rows)} listings, {lowering} suggested decreases, "
               f"{flagged} flagged. No changes made.")
    if held is not None:
        status = "needs_review" if "needs review" in held or "not approved" in held else "succeeded"
        return JobResult(status, summary=f"Active held ({held}) {summary}"[:240])
    return JobResult("needs_review" if flagged else "succeeded", summary=summary)


@dataclass(frozen=True)
class PreparedCallbackPlan:
    callbacks: Mapping[str, Callable[[], JobResult]]
    enabled_jobs: frozenset[str]
    order_poll_interval_minutes: int
    order_poll_phase: str
    repricer_live_mode_at_build: bool


def existing_business_services() -> BusinessJobServices:
    """Resolve service functions only when an operator builds a real plan.

    Imports do not run a job. The caller must still have the reviewed writer
    handoff, schema, credentials, schedule gates and production authorization.
    """
    from services.daily_sync import run_daily_sync
    from services.repricer_run import run_repricer
    from services.stockx_order_sheet_sync import sync_stockx_payout_ready_orders
    from utils.stockx_api import ensure_valid_token

    return BusinessJobServices(ensure_valid_token, run_daily_sync,
                               sync_stockx_payout_ready_orders, run_repricer)


def _switch(environment, name, *, default="1") -> bool:
    value = environment.get(name, default)
    if value not in {"0", "1"}:
        raise ValueError(f"{name} must be 0 or 1 for the prepared job plan.")
    return value == "1"


def prepared_business_callbacks(*, services: BusinessJobServices,
                                environment: Mapping[str, str], enabled=False,
                                previous_owner_stopped=False,
                                order_poll_policy_reviewed=False,
                                requested_jobs: frozenset[str] | None = None,
                                app_repricer: AppScheduledRepricer | None = None,
                                activity_digest: Callable[[], object] | None = None) -> PreparedCallbackPlan:
    """Return callables and the exact jobs to pass to the prepared runtime.

    The existing legacy repricer uses a guarded live scheduled run when
    REPRICER_LIVE_ENABLED=1. Its persistent operator switch, budget, ledger,
    preflight and verification remain inside run_repricer; this layer never
    bypasses or resets them. Manual runs are not scheduled here.
    """
    if not isinstance(services, BusinessJobServices) or not isinstance(environment, Mapping):
        raise ValueError("Supply explicit services and a reviewed environment mapping.")
    if type(enabled) is not bool:
        raise ValueError("Job plan enablement must be an explicit boolean.")
    if app_repricer is not None and not isinstance(app_repricer, AppScheduledRepricer):
        raise ValueError("Supply the explicit app repricer schedule.")
    if enabled and previous_owner_stopped is not True:
        raise ValueError("Confirm the previous writer is stopped before preparing jobs.")
    order_enabled = _switch(environment, "STOCKX_SYNC_POLL_ENABLED")
    repricer_enabled = _switch(environment, "REPRICER_SCHEDULE_ENABLED")
    live = _switch(environment, "REPRICER_LIVE_ENABLED", default="0")
    raw_interval = environment.get("STOCKX_SYNC_POLL_INTERVAL_MINUTES", "180")
    try:
        interval = Decimal(str(raw_interval))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("Review the StockX order poll interval before handoff.") from None
    if not interval.is_finite() or interval != Decimal(180):
        # The prepared scheduler uses a saved 180-minute relative interval.
        # Silently accepting an old custom interval would change sales timing.
        raise ValueError("The prepared order scheduler supports only a reviewed 180-minute interval.")
    available = frozenset({"inventory_daily"})  # The existing daily cog has no disable switch.
    if order_enabled:
        available |= {"stockx_orders"}
    if repricer_enabled:
        available |= {"repricer_morning", "repricer_evening"}
    if activity_digest is not None:
        if not callable(activity_digest):
            raise ValueError("Supply a callable Activity digest recorder.")
        available |= {"activity_digest"}  # Counts-only and quiet; no business write.
    if requested_jobs is not None and (not isinstance(requested_jobs, frozenset)
                                       or not requested_jobs <= available):
        raise ValueError("Choose only jobs enabled by the existing schedule switches.")
    selected = available if requested_jobs is None else requested_jobs
    if enabled and "stockx_orders" in selected and order_poll_policy_reviewed is not True:
        raise ValueError("Review the order poll cadence and restart policy before enabling this job.")

    def require_job(name):
        if not enabled or name not in selected:
            raise RuntimeError("This prepared business job is disabled.")

    def invoke_writing_job(callback, adapter):
        # Once the service starts, an exception may follow a successful remote
        # write with a lost reply. Do not present that as an ordinary failure
        # which can be retried without checking external systems.
        try:
            return adapter(callback())
        except Exception:
            return JobResult("needs_review", "Job outcome is uncertain. Check external systems before retrying.")

    def inventory_daily():
        require_job("inventory_daily")
        services.ensure_valid_token()
        return invoke_writing_job(services.daily_sync, daily_sync_result)

    def stockx_orders():
        require_job("stockx_orders")
        services.ensure_valid_token()
        return invoke_writing_job(services.order_sync, order_sync_result)

    def repricer(slot_name):
        def run():
            require_job(slot_name)
            if app_repricer is not None:
                from datetime import datetime, timezone
                from mobile_app.job_scheduler import TORONTO

                # Same identity as the scheduler's daily slot ID.
                day = datetime.now(timezone.utc).astimezone(TORONTO).date().isoformat()
                services.ensure_valid_token()
                try:
                    return app_repricer_slot_result(app_repricer, f"{slot_name}:{day}")
                except Exception:
                    return JobResult("needs_review",
                                     "Repricer outcome is uncertain. Check the saved report before retrying.")
            # Match the bot's per-run environment gate. No default to live mode;
            # the service's persisted switch can still skip the scheduled run.
            active_live = _switch(environment, "REPRICER_LIVE_ENABLED", default="0")
            services.ensure_valid_token()
            return invoke_writing_job(
                lambda: services.run_repricer("schedule", live=active_live),
                guarded_live_repricer_result if active_live else repricer_result,
            )
        return run

    def digest_job():
        require_job("activity_digest")
        try:
            return activity_digest_result(activity_digest())
        except Exception:
            return JobResult("failed", summary="Daily Activity digest could not be recorded.")

    callbacks = {
        "activity_digest": digest_job,
        "inventory_daily": inventory_daily,
        "stockx_orders": stockx_orders,
        "repricer_morning": repricer("repricer_morning"),
        "repricer_evening": repricer("repricer_evening"),
    }
    assert set(callbacks) == set(JOB_NAMES)
    return PreparedCallbackPlan(
        callbacks=callbacks, enabled_jobs=selected if enabled else frozenset(),
        order_poll_interval_minutes=180,
        order_poll_phase="relative_180m_saved_claim" if "stockx_orders" in selected else "disabled",
        repricer_live_mode_at_build=live if app_repricer is None else app_repricer.active_approved,
    )
