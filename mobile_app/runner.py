"""Opt-in InventoryIQ process entry point, without a legacy client.

This does not change ECS ownership. Recurring jobs are disabled unless a caller
injects an isolated-test runtime or an explicit, separately approved business
handoff. ``main()`` supplies neither, so environment flags alone cannot start
production jobs.
Push delivery also needs explicit public configuration, a reviewed factory and
its own default-off switch; ``main()`` supplies none of these dependencies.
"""

import os
import signal
import threading


def _check_runtime():
    if os.getenv("INVENTORYIQ_RUNTIME") != "standalone":
        raise ValueError("Set INVENTORYIQ_RUNTIME=standalone to start InventoryIQ without legacy.")
    if os.getenv("PHONE_APP_ENABLED") != "1":
        raise ValueError("Set PHONE_APP_ENABLED=1 explicitly for the standalone app.")
    if os.getenv("CREDENTIALS_BACKEND") != "aws":
        raise ValueError("The prepared business app requires AWS credentials.")


def _check_jobs(create_job_runtime_fn, production_handoff, production_services):
    enabled = os.getenv("INVENTORYIQ_JOBS_ENABLED", "0")
    if enabled not in {"0", "1"}:
        raise ValueError("INVENTORYIQ_JOBS_ENABLED must be 0 or 1.")
    if enabled == "1":
        scope = os.getenv("INVENTORYIQ_JOBS_SCOPE")
        if scope == "isolated_test" and callable(create_job_runtime_fn):
            return scope
        if scope == "production_prepared" and create_job_runtime_fn is None:
            from mobile_app.production_business_runtime import ProductionJobHandoff
            from mobile_app.production_job_callbacks import BusinessJobServices

            if (isinstance(production_handoff, ProductionJobHandoff)
                    and isinstance(production_services, BusinessJobServices)
                    and production_handoff.old_owner_stopped is True
                    and bool(production_handoff.jobs_to_start)):
                return scope
        raise ValueError("Scheduled jobs require an injected isolated runtime or reviewed production handoff.")
    return None


def _check_push(config, factory):
    enabled = os.getenv("INVENTORYIQ_PUSH_ENABLED", "0")
    if enabled not in {"0", "1"}:
        raise ValueError("INVENTORYIQ_PUSH_ENABLED must be 0 or 1.")
    if enabled == "0":
        return False
    from mobile_app.push_subscriptions import PushConfig
    if (os.getenv("INVENTORYIQ_PUSH_SCOPE") != "production_prepared"
            or not isinstance(config, PushConfig) or not config.enabled
            or not callable(factory)):
        raise ValueError("Push requires explicit public configuration and a reviewed production runtime factory.")
    return True


def run(stop_event, *, load_credentials_fn=None, start_business_app_fn=None,
        create_job_runtime_fn=None, production_handoff=None,
        production_services=None, source_history_factory=None,
        push_config=None, create_push_runtime_fn=None,
        repricer_app_factory=None, app_repricer_factory=None, activity_review=False,
        business_operations_factory=None, feed_trigger_factory=None,
        catalogue_bridge_factory=None, business_purchase_intake_factory=None,
        business_workflows_factory=None):
    """Start one web listener and close it after a stop signal.

    Optional injected functions let tests verify lifecycle without opening a
    listener, reading secrets, or contacting the production database.
    """
    _check_runtime()
    _check_jobs(create_job_runtime_fn, production_handoff, production_services)
    _check_push(push_config, create_push_runtime_fn)
    if source_history_factory is not None and not callable(source_history_factory):
        raise ValueError("Supply a source history factory, not a storage setting.")
    for factory in (repricer_app_factory, app_repricer_factory):
        if factory is not None and not callable(factory):
            raise ValueError("Supply repricer factories, not settings.")
    if app_repricer_factory is not None and production_handoff is None:
        raise ValueError("App-owned repricer slots need the reviewed production handoff.")
    if business_operations_factory is not None and (
            not callable(business_operations_factory) or production_handoff is None):
        # Business writes need the stopped-writer handoff: one writer only.
        raise ValueError("Business operations need a factory and the reviewed production handoff.")
    if business_purchase_intake_factory is not None and (
            not callable(business_purchase_intake_factory)
            or getattr(production_handoff, "purchase_intake_approved", False) is not True):
        # Live purchases need the stopped-writer handoff that explicitly approves them.
        raise ValueError("Live purchase intake needs a factory and a reviewed handoff approving it.")
    if business_workflows_factory is not None and (
            not callable(business_workflows_factory)
            or getattr(production_handoff, "app_workflows_approved", False) is not True):
        # Edit/Delete/sales write the live Sheet: only with the stopped-writer handoff.
        raise ValueError("App workflows need a factory and a reviewed handoff approving them.")
    if feed_trigger_factory is not None and not callable(feed_trigger_factory):
        raise ValueError("Supply a FEED trigger factory, not a setting.")
    if catalogue_bridge_factory is not None and not callable(catalogue_bridge_factory):
        raise ValueError("Supply a catalogue bridge factory, not a setting.")
    from mobile_app.repricer_app_routes import SchedulerStateHolder
    scheduler_state = SchedulerStateHolder()
    if load_credentials_fn is None:
        from services.credentials import load_credentials as load_credentials_fn
    if start_business_app_fn is None:
        from mobile_app.business import start_business_app as start_business_app_fn

    load_credentials_fn()
    _check_runtime()  # A credential source must not turn on a second role.
    jobs_scope = _check_jobs(create_job_runtime_fn, production_handoff, production_services)
    push_enabled = _check_push(push_config, create_push_runtime_fn)
    app_options = {}
    if source_history_factory is not None:
        app_options["source_history_factory"] = source_history_factory
    if push_enabled:
        app_options["push_config"] = push_config
    if activity_review is True:
        app_options["activity_review"] = True
    if repricer_app_factory is not None:
        app_options["repricer_app_factory"] = lambda engine: repricer_app_factory(engine, scheduler_state)
    if business_operations_factory is not None:
        app_options["business_operations_factory"] = business_operations_factory
    if business_purchase_intake_factory is not None:
        app_options["business_purchase_intake_factory"] = business_purchase_intake_factory
    if business_workflows_factory is not None:
        app_options["business_workflows_factory"] = business_workflows_factory
    if feed_trigger_factory is not None:
        app_options["feed_trigger_factory"] = feed_trigger_factory
    if catalogue_bridge_factory is not None:
        app_options["catalogue_bridge_factory"] = catalogue_bridge_factory
    runtime = start_business_app_fn(**app_options)
    if runtime is None:
        raise RuntimeError("InventoryIQ listener did not start.")
    jobs = push = feed_poller = catalogue_poller = None
    try:
        feed_bridge = getattr(runtime, "feed_trigger", None)
        if feed_bridge is not None:
            # Only when FEED is configured: keep reading its result queue until shutdown.
            from mobile_app.feed_runtime import FeedScanPoller
            feed_poller = FeedScanPoller(feed_bridge)
            feed_poller.start()
        catalogue_bridge = getattr(runtime, "catalogue_bridge", None)
        if catalogue_bridge is not None:
            # Only when the catalogue queues are configured: deliver results and expire requests.
            from mobile_app.catalogue_runtime import CatalogueDeliveryPoller
            catalogue_poller = CatalogueDeliveryPoller(catalogue_bridge)
            catalogue_poller.start()
        if push_enabled:
            from mobile_app.production_push_runtime import PreparedProductionPushRuntime
            from mobile_app.registered_push_runtime import RegisteredDevicePushRuntime
            push = create_push_runtime_fn(runtime)
            valid = ((isinstance(push, RegisteredDevicePushRuntime) and push.engine is runtime.engine)
                     or (isinstance(push, PreparedProductionPushRuntime)
                         and not isinstance(push, RegisteredDevicePushRuntime)
                         and push.outbox.engine is runtime.engine))
            if push is not None and not valid:
                push = None
                raise ValueError("Supply a prepared push runtime sharing the business engine.")
            if push is not None:
                push.start()
        if jobs_scope == "isolated_test":
            jobs = create_job_runtime_fn()
            jobs.start()
        elif jobs_scope == "production_prepared":
            from mobile_app.production_business_runtime import build_prepared_job_runtime

            options = {"push_outbox": push.outbox} if push is not None and push.outbox is not None else {}
            if app_repricer_factory is not None:
                options["app_repricer"] = app_repricer_factory(runtime.engine)
            jobs = build_prepared_job_runtime(runtime, handoff=production_handoff,
                                              services=production_services, **options)
            jobs.start()
            if repricer_app_factory is not None:
                scheduler_state.bind(jobs)
        stop_event.wait()
    finally:
        # A timed-out worker may still use the engine. Retain ownership and
        # shared resources until shutdown can be retried; never dispose them
        # underneath an in-flight business operation or provider request.
        if feed_poller is not None:
            feed_poller.close()
        if catalogue_poller is not None:
            catalogue_poller.close()
        if jobs is not None:
            jobs.close()
        if push is not None:
            push.close()
        runtime.close()


def main():
    stop_event = threading.Event()

    def request_stop(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    run(stop_event)


if __name__ == "__main__":
    main()
