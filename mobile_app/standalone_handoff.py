"""Reviewed standalone InventoryIQ handoff: the standalone production entry.

Environment flags alone never start business jobs. The operator supplies a
reviewed JSON handoff (a file at INVENTORYIQ_HANDOFF_FILE, or the same JSON in
INVENTORYIQ_HANDOFF_JSON as set by Terraform on ECS) recording that the
previous writer is stopped and drained, the exact jobs to own, the order-poll
review, whether Active repricing is approved and whether live scanner purchases
(replacing purchase intake) are approved, and whether the app's Edit/Delete, receiving,
direct-sale, carton and shipment workflows may write the live Sheet. With the file it also injects the business
sync/retry/reconcile/link controls and shared LAUNCH/Brand history; the purchase
intake controller is injected only when purchase_intake_approved is true.
Without the file this entry starts the web app with no jobs and no repricer
or business operation controls.

Nothing here runs at import. Starting it is a deployment action that still
needs the owner's separate, action-specific approval.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path


HANDOFF_FIELDS = frozenset({
    "old_owner_stopped", "jobs_to_start", "order_poll_policy_reviewed",
    "previous_order_poll_at", "live_repricing_approved", "purchase_intake_approved",
    "app_workflows_approved", "reviewed_by", "reviewed_at",
})


def load_reviewed_handoff(path):
    """Parse the handoff file strictly; any missing, extra or loose field is refused."""
    return parse_reviewed_handoff(Path(path).read_text(encoding="utf-8"))


def parse_reviewed_handoff(text):
    """Parse handoff JSON text (the file, or INVENTORYIQ_HANDOFF_JSON on ECS)."""
    from mobile_app.job_scheduler import JOB_NAMES
    from mobile_app.production_business_runtime import ProductionJobHandoff

    raw = json.loads(text)
    if not isinstance(raw, dict) or set(raw) != HANDOFF_FIELDS:
        raise ValueError("The handoff file must contain exactly the reviewed fields.")
    for name in ("old_owner_stopped", "order_poll_policy_reviewed", "live_repricing_approved",
                 "purchase_intake_approved", "app_workflows_approved"):
        if type(raw[name]) is not bool:
            raise ValueError(f"{name} must be true or false.")
    if raw["old_owner_stopped"] is not True:
        raise ValueError("Stop and drain the legacy writer before the handoff.")
    jobs = raw["jobs_to_start"]
    if (not isinstance(jobs, list) or not jobs or len(set(jobs)) != len(jobs)
            or not set(jobs) <= set(JOB_NAMES)):
        raise ValueError("List the exact business jobs to own.")
    for name in ("reviewed_by", "reviewed_at"):
        if not isinstance(raw[name], str) or not raw[name].strip():
            raise ValueError("Record who reviewed the handoff and when.")
    previous = raw["previous_order_poll_at"]
    if previous is not None:
        previous = datetime.fromisoformat(previous)
        if previous.tzinfo is None:
            raise ValueError("The previous order poll time needs a time zone.")
    return ProductionJobHandoff(
        old_owner_stopped=True, order_poll_policy_reviewed=raw["order_poll_policy_reviewed"],
        previous_order_poll_at=previous, jobs_to_start=frozenset(jobs),
        live_repricing_approved=raw["live_repricing_approved"],
        purchase_intake_approved=raw["purchase_intake_approved"],
        app_workflows_approved=raw["app_workflows_approved"])


def business_repricer_factories(*, live_repricing_approved: bool, reader_factory=None, sheet_factory=None):
    """Factories for app repricer controls and saved-mode scheduled slots.

    Each action gets a fresh token check, a budgeted StockX reader and a
    current Sheet handle. The log, repository and controls use DATABASE_URL.
    The local rehearsal passes ``reader_factory``/``sheet_factory`` (synthetic
    StockX reader, copied Sheet); production passes neither.
    """
    if type(live_repricing_approved) is not bool:
        raise ValueError("Active approval must be an explicit boolean.")
    if (reader_factory is None) != (sheet_factory is None) or not all(
            factory is None or callable(factory) for factory in (reader_factory, sheet_factory)):
        raise ValueError("Supply both a reader and a Sheet factory, or neither.")

    def parts():
        from services.inventory_repository import InventoryRepository
        from services.repricer_log import RepricerLog
        return RepricerLog(), InventoryRepository()

    def reader():
        from services.repricer_run import REPRICER_REQUEST_BUDGET
        if reader_factory is not None:
            return reader_factory(REPRICER_REQUEST_BUDGET)
        from services.stockx_selling import StockxSellingReader
        from utils.stockx_api import ensure_valid_token
        ensure_valid_token()
        return StockxSellingReader(max_requests=REPRICER_REQUEST_BUDGET)

    def sheet():
        if sheet_factory is not None:
            return sheet_factory()
        from services.sheets import get_inventory_sheet
        return get_inventory_sheet()

    def repricer_app_factory(_engine, scheduler_state):
        from mobile_app.repricer_app_routes import AppRepricer
        log, repository = parts()
        return AppRepricer(scope="business", repository=repository, log=log, reader_factory=reader,
                           sheet_factory=sheet, scheduler_state=scheduler_state)

    def app_repricer_factory(_engine):
        from mobile_app.production_job_callbacks import AppScheduledRepricer
        from services.repricer_app import RepricerControls
        from services.repricer_ghost import run_ghost
        from services.repricer_run import SCHEDULE, run_repricer
        log, repository = parts()

        def ghost(request_id):
            return run_ghost(request_id, reader=reader(), repository=repository, sheet=sheet(), log=log,
                             trigger="app_schedule_ghost")

        def active(write_gate):
            # The existing guarded scheduled live run (link, Min Ask, decreases);
            # the app gate replaces the legacy legacy switch.
            injected = {} if reader_factory is None else {"reader": reader(), "sheet": sheet()}
            return run_repricer(SCHEDULE, repository=repository, log=log, live=True, write_gate=write_gate,
                                **injected)

        return AppScheduledRepricer(RepricerControls(log), log, ghost, active, live_repricing_approved)

    return repricer_app_factory, app_repricer_factory


def business_operations_factory(engine):
    """App controls for inventory sync, sales sync, Sheet retry, !reconcile and
    listing link, calling those commands' own services under the same lock."""
    from mobile_app.business_operations import BusinessOperations, existing_operation_services
    return BusinessOperations(engine=engine, services=existing_operation_services())


def business_purchase_intake_factory(engine):
    """Live scanner purchases on the shared database, mirrored to the Sheet with
    purchase intake's own Sheet path. Reads nothing until a purchase is reviewed."""
    from mobile_app.business_purchase_intake import business_purchase_intake
    return business_purchase_intake(engine)


def business_workflows_factory(engine):
    """Edit/Undo, Delete/Restore, receiving, direct sales, cartons and shipments
    on the shared database and the guarded live Sheet."""
    from mobile_app.business_workflows import build_business_workflows
    return build_business_workflows(engine)


def feed_trigger_factory(engine):
    """The real FEED scan bridge when both PHONE_FEED_*_QUEUE_URL settings name a
    queue; otherwise None, which leaves the FEED scan button unavailable."""
    from mobile_app.feed_runtime import configured_feed_trigger
    return configured_feed_trigger(engine)


def catalogue_bridge_factory(engine):
    """The real catalogue check bridge when both PHONE_CATALOGUE_*_QUEUE_URL settings
    name a queue; otherwise None, which leaves catalogue checks unavailable."""
    from mobile_app.catalogue_runtime import configured_catalogue_bridge
    return configured_catalogue_bridge(engine)


def main():
    import signal
    import threading
    from mobile_app import runner

    path = os.getenv("INVENTORYIQ_HANDOFF_FILE", "").strip()
    text = os.getenv("INVENTORYIQ_HANDOFF_JSON", "").strip()
    if path and text:
        raise ValueError("Supply the handoff as a file or as INVENTORYIQ_HANDOFF_JSON, not both.")
    if not path and not text:
        runner.main()
        return
    from mobile_app.production_job_callbacks import existing_business_services
    from mobile_app.production_push_setup import configured_push_config, push_runtime_factory
    from mobile_app.source_activity import prepared_shared_source_history
    handoff = load_reviewed_handoff(path) if path else parse_reviewed_handoff(text)
    push_config = configured_push_config()
    push_options = ({} if push_config is None else
                    {"push_config": push_config, "create_push_runtime_fn": push_runtime_factory(push_config)})
    repricer_app_factory, app_repricer_factory = business_repricer_factories(
        live_repricing_approved=handoff.live_repricing_approved)
    stop_event = threading.Event()
    for name in ("SIGINT", "SIGTERM"):
        signal.signal(getattr(signal, name), lambda *_: stop_event.set())
    runner.run(stop_event, **push_options,
               production_handoff=handoff, production_services=existing_business_services(),
               repricer_app_factory=repricer_app_factory, app_repricer_factory=app_repricer_factory,
               activity_review=True, business_operations_factory=business_operations_factory,
               source_history_factory=prepared_shared_source_history,
               feed_trigger_factory=feed_trigger_factory, catalogue_bridge_factory=catalogue_bridge_factory,
               business_purchase_intake_factory=(
                   business_purchase_intake_factory if handoff.purchase_intake_approved is True else None),
               business_workflows_factory=(
                   business_workflows_factory if handoff.app_workflows_approved is True else None))


if __name__ == "__main__":
    main()
