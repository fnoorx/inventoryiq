import threading
from types import SimpleNamespace

import pytest

from mobile_app.runner import run
from mobile_app.production_business_runtime import ProductionJobHandoff
from mobile_app.production_job_callbacks import BusinessJobServices


def settings(monkeypatch):
    monkeypatch.setenv("INVENTORYIQ_RUNTIME", "standalone")
    monkeypatch.setenv("PHONE_APP_ENABLED", "1")
    monkeypatch.setenv("CREDENTIALS_BACKEND", "aws")
    monkeypatch.delenv("INVENTORYIQ_JOBS_ENABLED", raising=False)
    monkeypatch.delenv("INVENTORYIQ_JOBS_SCOPE", raising=False)
    monkeypatch.delenv("INVENTORYIQ_PUSH_ENABLED", raising=False)
    monkeypatch.delenv("INVENTORYIQ_PUSH_SCOPE", raising=False)


@pytest.mark.parametrize("name,value", [
    ("INVENTORYIQ_RUNTIME", ""),
    ("PHONE_APP_ENABLED", "0"),
    ("CREDENTIALS_BACKEND", "local"),
])
def test_no_secret_or_server_work_when_runtime_roles_are_unsafe(monkeypatch, name, value):
    settings(monkeypatch)
    monkeypatch.setenv(name, value)
    calls = []
    with pytest.raises(ValueError):
        run(threading.Event(), load_credentials_fn=lambda: calls.append("credentials"),
            start_business_app_fn=lambda: calls.append("server"))
    assert calls == []


def test_standalone_lifecycle_closes_listener(monkeypatch):
    settings(monkeypatch)
    calls = []
    stopped = threading.Event(); stopped.set()
    runtime = SimpleNamespace(close=lambda: calls.append("closed"))
    run(stopped, load_credentials_fn=lambda: calls.append("credentials"),
        start_business_app_fn=lambda: (calls.append("started"), runtime)[1])
    assert calls == ["credentials", "started", "closed"]


def test_failed_listener_does_not_wait_forever(monkeypatch):
    settings(monkeypatch)
    with pytest.raises(RuntimeError, match="did not start"):
        run(threading.Event(), load_credentials_fn=lambda: None,
            start_business_app_fn=lambda: None)


def test_wait_failure_still_closes_listener(monkeypatch):
    settings(monkeypatch)
    calls = []
    runtime = SimpleNamespace(close=lambda: calls.append("closed"))

    class InterruptedStop:
        def wait(self):
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run(InterruptedStop(), load_credentials_fn=lambda: None,
            start_business_app_fn=lambda: runtime)
    assert calls == ["closed"]


def test_scheduler_factory_is_unused_by_default(monkeypatch):
    settings(monkeypatch)
    calls = []
    stopped = threading.Event(); stopped.set()
    run(stopped, load_credentials_fn=lambda: None,
        start_business_app_fn=lambda: SimpleNamespace(close=lambda: calls.append("web closed")),
        create_job_runtime_fn=lambda: calls.append("jobs created"))
    assert calls == ["web closed"]


def test_shared_source_history_is_explicitly_injected_into_standalone_app(monkeypatch):
    settings(monkeypatch)
    calls = []
    stopped = threading.Event(); stopped.set()
    factory = lambda engine: None

    def start(*, source_history_factory):
        assert source_history_factory is factory
        calls.append("web started")
        return SimpleNamespace(close=lambda: calls.append("web closed"))

    run(stopped, load_credentials_fn=lambda: calls.append("credentials"),
        start_business_app_fn=start, source_history_factory=factory)
    assert calls == ["credentials", "web started", "web closed"]


def test_invalid_source_history_factory_fails_before_credentials(monkeypatch):
    settings(monkeypatch)
    calls = []
    with pytest.raises(ValueError, match="source history factory"):
        run(threading.Event(), load_credentials_fn=lambda: calls.append("credentials"),
            start_business_app_fn=lambda: None, source_history_factory="enabled")
    assert calls == []


@pytest.mark.parametrize("enabled,scope,factory", [
    ("yes", "isolated_test", True),
    ("1", "production", True),
    ("1", "", True),
    ("1", "isolated_test", False),
])
def test_jobs_require_explicit_test_scope_and_injected_factory(monkeypatch, enabled, scope, factory):
    settings(monkeypatch)
    monkeypatch.setenv("INVENTORYIQ_JOBS_ENABLED", enabled)
    monkeypatch.setenv("INVENTORYIQ_JOBS_SCOPE", scope)
    calls = []
    with pytest.raises(ValueError):
        run(threading.Event(), load_credentials_fn=lambda: calls.append("credentials"),
            start_business_app_fn=lambda: calls.append("web"),
            create_job_runtime_fn=(lambda: calls.append("jobs")) if factory else None)
    assert calls == []


def test_listener_and_opt_in_jobs_share_shutdown_lifecycle(monkeypatch):
    settings(monkeypatch)
    monkeypatch.setenv("INVENTORYIQ_JOBS_ENABLED", "1")
    monkeypatch.setenv("INVENTORYIQ_JOBS_SCOPE", "isolated_test")
    calls = []
    stopped = threading.Event(); stopped.set()
    jobs = SimpleNamespace(start=lambda: calls.append("jobs started"),
                           close=lambda: calls.append("jobs closed"))
    run(stopped, load_credentials_fn=lambda: calls.append("credentials"),
        start_business_app_fn=lambda: (calls.append("web started"),
            SimpleNamespace(close=lambda: calls.append("web closed")))[1],
        create_job_runtime_fn=lambda: jobs)
    assert calls == ["credentials", "web started", "jobs started", "jobs closed", "web closed"]


def test_job_start_failure_still_closes_both_runtimes(monkeypatch):
    settings(monkeypatch)
    monkeypatch.setenv("INVENTORYIQ_JOBS_ENABLED", "1")
    monkeypatch.setenv("INVENTORYIQ_JOBS_SCOPE", "isolated_test")
    calls = []

    def start():
        raise RuntimeError("ownership unavailable")

    with pytest.raises(RuntimeError, match="ownership unavailable"):
        run(threading.Event(), load_credentials_fn=lambda: None,
            start_business_app_fn=lambda: SimpleNamespace(close=lambda: calls.append("web closed")),
            create_job_runtime_fn=lambda: SimpleNamespace(start=start,
                close=lambda: calls.append("jobs closed")))
    assert calls == ["jobs closed", "web closed"]


def test_job_close_failure_retains_shared_resources(monkeypatch):
    settings(monkeypatch)
    monkeypatch.setenv("INVENTORYIQ_JOBS_ENABLED", "1")
    monkeypatch.setenv("INVENTORYIQ_JOBS_SCOPE", "isolated_test")
    calls = []
    stopped = threading.Event(); stopped.set()

    def close():
        raise RuntimeError("job still running")

    with pytest.raises(RuntimeError, match="still running"):
        run(stopped, load_credentials_fn=lambda: None,
            start_business_app_fn=lambda: SimpleNamespace(close=lambda: calls.append("web closed")),
            create_job_runtime_fn=lambda: SimpleNamespace(start=lambda: None, close=close))
    assert calls == []


def test_environment_alone_cannot_start_production_jobs(monkeypatch):
    settings(monkeypatch)
    monkeypatch.setenv("INVENTORYIQ_JOBS_ENABLED", "1")
    monkeypatch.setenv("INVENTORYIQ_JOBS_SCOPE", "production_prepared")
    calls = []
    with pytest.raises(ValueError, match="reviewed production handoff"):
        run(threading.Event(), load_credentials_fn=lambda: calls.append("credentials"),
            start_business_app_fn=lambda: calls.append("web"))
    assert calls == []


def test_explicit_production_handoff_uses_one_web_and_job_lifecycle(monkeypatch):
    settings(monkeypatch)
    monkeypatch.setenv("INVENTORYIQ_JOBS_ENABLED", "1")
    monkeypatch.setenv("INVENTORYIQ_JOBS_SCOPE", "production_prepared")
    calls = []
    web = SimpleNamespace(close=lambda: calls.append("web closed"))
    jobs = SimpleNamespace(start=lambda: calls.append("jobs started"),
                           close=lambda: calls.append("jobs closed"))
    handoff = ProductionJobHandoff(old_owner_stopped=True,
                                   jobs_to_start=frozenset({"inventory_daily"}))
    services = BusinessJobServices(lambda: None, lambda: None, lambda: None, lambda *a, **k: None)

    def build(received_web, *, handoff, services):
        assert received_web is web
        calls.append("jobs built")
        return jobs

    monkeypatch.setattr("mobile_app.production_business_runtime.build_prepared_job_runtime", build)
    stopped = threading.Event(); stopped.set()
    run(stopped, load_credentials_fn=lambda: calls.append("credentials"),
        start_business_app_fn=lambda: (calls.append("web started"), web)[1],
        production_handoff=handoff, production_services=services)
    assert calls == ["credentials", "web started", "jobs built", "jobs started",
                     "jobs closed", "web closed"]


def test_production_handoff_stopped_assertion_is_checked_before_credentials(monkeypatch):
    settings(monkeypatch)
    monkeypatch.setenv("INVENTORYIQ_JOBS_ENABLED", "1")
    monkeypatch.setenv("INVENTORYIQ_JOBS_SCOPE", "production_prepared")
    calls = []
    handoff = ProductionJobHandoff(jobs_to_start=frozenset({"inventory_daily"}))
    services = BusinessJobServices(lambda: None, lambda: None, lambda: None, lambda *a, **k: None)
    with pytest.raises(ValueError):
        run(threading.Event(), load_credentials_fn=lambda: calls.append("credentials"),
            start_business_app_fn=lambda: calls.append("web"),
            production_handoff=handoff, production_services=services)
    assert calls == []


def test_repricer_controls_see_the_actual_job_owner_after_handoff(monkeypatch):
    settings(monkeypatch)
    monkeypatch.setenv("INVENTORYIQ_JOBS_ENABLED", "1")
    monkeypatch.setenv("INVENTORYIQ_JOBS_SCOPE", "production_prepared")
    seen = {}
    web = SimpleNamespace(close=lambda: None, engine="engine")
    jobs = SimpleNamespace(start=lambda: None, close=lambda: None,
                           state=lambda: {"running": True, "owner": "postgres_lock"})
    handoff = ProductionJobHandoff(old_owner_stopped=True, jobs_to_start=frozenset({"repricer_morning"}))
    services = BusinessJobServices(lambda: None, lambda: None, lambda: None, lambda *a, **k: None)

    def build(received_web, *, handoff, services, app_repricer):
        seen["app_repricer"] = app_repricer
        return jobs

    def start_app(*, repricer_app_factory):
        seen["holder_before"] = None
        seen["controls"] = repricer_app_factory("engine")
        return web

    def controls_factory(engine, scheduler_state):
        seen["scheduler_state"] = scheduler_state
        return "controls"

    monkeypatch.setattr("mobile_app.production_business_runtime.build_prepared_job_runtime", build)
    stopped = threading.Event(); stopped.set()
    run(stopped, load_credentials_fn=lambda: None, start_business_app_fn=start_app,
        production_handoff=handoff, production_services=services,
        repricer_app_factory=controls_factory, app_repricer_factory=lambda engine: ("slots", engine))
    assert seen["controls"] == "controls" and seen["app_repricer"] == ("slots", "engine")
    assert seen["scheduler_state"]() == {"running": True, "owner": "postgres_lock"}


def test_reviewed_handoff_file_is_strict(tmp_path):
    import json
    from mobile_app.standalone_handoff import load_reviewed_handoff

    good = {"old_owner_stopped": True, "jobs_to_start": ["repricer_morning", "repricer_evening"],
            "order_poll_policy_reviewed": False, "previous_order_poll_at": None,
            "live_repricing_approved": False, "purchase_intake_approved": False, "app_workflows_approved": False,
            "reviewed_by": "owner", "reviewed_at": "2026-11-16"}
    path = tmp_path / "handoff.json"
    path.write_text(json.dumps(good), encoding="utf-8")
    handoff = load_reviewed_handoff(path)
    assert handoff.jobs_to_start == {"repricer_morning", "repricer_evening"}
    assert handoff.live_repricing_approved is False
    assert handoff.purchase_intake_approved is False
    path.write_text(json.dumps({**good, "purchase_intake_approved": True}), encoding="utf-8")
    assert load_reviewed_handoff(path).purchase_intake_approved is True
    missing = dict(good)
    del missing["purchase_intake_approved"]
    for bad in ({**good, "old_owner_stopped": False}, {**good, "jobs_to_start": ["unknown"]},
                {**good, "live_repricing_approved": "yes"}, {**good, "extra": 1},
                {**good, "purchase_intake_approved": "true"}, {**good, "purchase_intake_approved": 1},
                {**good, "purchase_intake_approved": None}, missing,
                {**good, "previous_order_poll_at": "2026-11-16T10:00:00"}):
        path.write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(ValueError):
            load_reviewed_handoff(path)
