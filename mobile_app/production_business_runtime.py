"""Explicit local composition for a future standalone business job owner.

No entry point constructs a handoff. Environment flags alone cannot make this
runtime start. The handoff is an operator assertion for a separately approved
cutover, not proof that the previous writer was stopped or that live writes
were authorized. This module starts no service or job during construction.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import os

from sqlalchemy.engine import Engine

from mobile_app.job_scheduler import JOB_NAMES
from mobile_app.production_job_callbacks import (
    AppScheduledRepricer, BusinessJobServices, prepared_business_callbacks,
)
from mobile_app.production_job_runtime import PreparedProductionJobRuntime
from mobile_app.push_delivery import PushDeliveryStore, enqueue_activity_push
from services.app_job_runs import JobRunStore


REPRICER_NAMES = frozenset({"repricer_morning", "repricer_evening"})


@dataclass(frozen=True)
class ProductionJobHandoff:
    old_owner_stopped: bool = False
    order_poll_policy_reviewed: bool = False
    previous_order_poll_at: datetime | None = None
    jobs_to_start: frozenset[str] = field(default_factory=frozenset)
    live_repricing_approved: bool = False
    # Live scanner purchases (replacing purchase intake); injected only when true.
    purchase_intake_approved: bool = False
    # Edit/Undo, Delete/Restore, receiving, direct sales, cartons and shipments
    # on the live Sheet and database; injected only when true.
    app_workflows_approved: bool = False


def _digest_recorder(engine, push_outbox):
    """Freeze the reviewed owner, routine consent and device scope at build time."""
    from mobile_app.activity_digest import record_daily_digest

    if (not isinstance(push_outbox, PushDeliveryStore) or push_outbox.engine is not engine
            or push_outbox.approved_subscription_ids is None):
        raise ValueError("Use an approved owner-bound push outbox on the same PostgreSQL engine.")
    owner, routine = push_outbox.owner, push_outbox.routine_enabled
    approved = push_outbox.approved_subscription_ids
    return lambda: record_daily_digest(engine, owner=owner, routine_enabled=routine,
                                       approved_subscription_ids=approved)


def build_prepared_job_runtime(web_runtime, *, handoff: ProductionJobHandoff,
                               services: BusinessJobServices, environment=None,
                               push_outbox: PushDeliveryStore | None = None,
                               app_repricer: AppScheduledRepricer | None = None,
                               **scheduler_options) -> PreparedProductionJobRuntime:
    """Bind the already-started web server's engine to reviewed job callbacks.

    Keep INVENTORYIQ_JOBS_ENABLED=0 for a read-only staged app. An enabled
    handoff requires at least one chosen job; only jobs listed in both the
    existing environment switches and the handoff run. Each live job still
    needs its own cutover approval outside code.
    """
    if not isinstance(handoff, ProductionJobHandoff):
        raise ValueError("Supply a reviewed production job handoff.")
    if handoff.old_owner_stopped is not True:
        raise ValueError("Confirm the previous writer has stopped and drained.")
    if (not isinstance(handoff.jobs_to_start, frozenset) or not handoff.jobs_to_start
            or not handoff.jobs_to_start <= set(JOB_NAMES)):
        raise ValueError("Choose at least one known, explicitly approved business job.")
    if not isinstance(services, BusinessJobServices):
        raise ValueError("Supply explicit existing business service bindings.")
    engine = getattr(web_runtime, "engine", None)
    if not isinstance(engine, Engine) or engine.dialect.name != "postgresql":
        raise ValueError("The business web listener must share its PostgreSQL engine with jobs.")
    # Freeze the reviewed switches for this owner. A later in-process change
    # must not turn a shadow-approved repricer into a live writer.
    reviewed_environment = dict(os.environ if environment is None else environment)
    digest = None
    if "activity_digest" in handoff.jobs_to_start:
        if push_outbox is None:
            # No alert device yet: record the digest in Activity only.
            from mobile_app.activity_digest import record_daily_digest
            digest = lambda: record_daily_digest(engine, owner="no-alert-devices", routine_enabled=False)
        else:
            digest = _digest_recorder(engine, push_outbox)
    plan = prepared_business_callbacks(
        services=services, environment=reviewed_environment,
        enabled=True, previous_owner_stopped=True,
        order_poll_policy_reviewed=handoff.order_poll_policy_reviewed,
        requested_jobs=handoff.jobs_to_start,
        app_repricer=app_repricer, activity_digest=digest,
    )
    if app_repricer is not None and app_repricer.active_approved is not handoff.live_repricing_approved:
        raise ValueError("App repricer Active approval must match the reviewed handoff.")
    if not handoff.jobs_to_start <= plan.enabled_jobs:
        raise ValueError("A requested business job is disabled by the existing environment switch.")
    if (handoff.jobs_to_start & REPRICER_NAMES and plan.repricer_live_mode_at_build
            and handoff.live_repricing_approved is not True):
        raise ValueError("Guarded live repricing needs its own explicit handoff approval.")
    if push_outbox is not None:
        if (not isinstance(push_outbox, PushDeliveryStore)
                or push_outbox.engine is not engine or not push_outbox.enabled
                or push_outbox.approved_subscription_ids is None
                or not callable(getattr(push_outbox.sender, "send_action", None))):
            raise ValueError("Use an approved owner-bound push outbox on the same PostgreSQL engine.")
        # Freeze the reviewed recipient and consent scope for this job owner.
        # Later mutation of a shared outbox object cannot broaden delivery.
        push_owner = push_outbox.owner
        routine_push_enabled = push_outbox.routine_enabled
        approved_device_ids = push_outbox.approved_subscription_ids

        def enqueue(connection, event_id, *, routine):
            return enqueue_activity_push(
                connection, event_id=event_id, owner=push_owner,
                routine_enabled=routine_push_enabled if routine else False,
                approved_subscription_ids=approved_device_ids,
            )

        store = JobRunStore(
            engine,
            enqueue_actionable=lambda connection, event_id: enqueue(connection, event_id, routine=False),
            enqueue_routine=lambda connection, event_id: enqueue(connection, event_id, routine=True),
        )
    else:
        store = JobRunStore(engine)
    return PreparedProductionJobRuntime(
        plan.callbacks, engine=engine, store=store,
        scope="production_prepared", previous_owner_stopped=True,
        enabled=True, enabled_jobs=handoff.jobs_to_start,
        initial_order_poll_at=handoff.previous_order_poll_at,
        **scheduler_options,
    )
