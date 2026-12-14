import base64
from types import SimpleNamespace
from threading import Event

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import serialization

from mobile_app.runner import run
from mobile_app.push_subscriptions import PushConfig
from mobile_app.production_push_runtime import PreparedProductionPushRuntime


def configuration(monkeypatch):
    for name, value in {"INVENTORYIQ_RUNTIME": "standalone", "PHONE_APP_ENABLED": "1",
                        "CREDENTIALS_BACKEND": "aws",
                        "INVENTORYIQ_JOBS_ENABLED": "0", "INVENTORYIQ_PUSH_ENABLED": "1",
                        "INVENTORYIQ_PUSH_SCOPE": "production_prepared"}.items():
        monkeypatch.setenv(name, value)
    public = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return PushConfig(enabled=True, public_key=base64.urlsafe_b64encode(public).decode().rstrip("="))


class Push(PreparedProductionPushRuntime):
    def __init__(self, engine, calls, fail_close=False):
        self._store = SimpleNamespace(engine=engine)
        self.calls, self.fail_close = calls, fail_close

    def start(self):
        self.calls.append("push started")

    def close(self):
        self.calls.append("push closed")
        if self.fail_close:
            raise RuntimeError("ownership retained")


def test_default_off_ignores_injected_factory_and_config(monkeypatch):
    config = configuration(monkeypatch)
    monkeypatch.setenv("INVENTORYIQ_PUSH_ENABLED", "0")
    stopped = Event(); stopped.set()
    calls = []
    run(stopped, load_credentials_fn=lambda: None,
        start_business_app_fn=lambda: SimpleNamespace(close=lambda: calls.append("web closed")),
        push_config=config, create_push_runtime_fn=lambda web: calls.append("built"))
    assert calls == ["web closed"]


@pytest.mark.parametrize("enabled,scope", [("yes", "production_prepared"), ("1", ""), ("1", "isolated_test")])
def test_environment_cannot_start_push_without_reviewed_injection(monkeypatch, enabled, scope):
    configuration(monkeypatch)
    monkeypatch.setenv("INVENTORYIQ_PUSH_ENABLED", enabled)
    monkeypatch.setenv("INVENTORYIQ_PUSH_SCOPE", scope)
    calls = []
    with pytest.raises(ValueError):
        run(Event(), load_credentials_fn=lambda: calls.append("credentials"))
    assert calls == []


def test_push_shares_web_engine_and_shutdown_order(monkeypatch):
    config = configuration(monkeypatch)
    calls = []
    engine = object()
    web = SimpleNamespace(engine=engine, close=lambda: calls.append("web closed"))
    stopped = Event(); stopped.set()

    def start(**options):
        assert options == {"push_config": config}
        calls.append("web started")
        return web

    run(stopped, load_credentials_fn=lambda: None, start_business_app_fn=start,
        push_config=config, create_push_runtime_fn=lambda received: Push(received.engine, calls))
    assert calls == ["web started", "push started", "push closed", "web closed"]


def test_push_timeout_retains_engine_and_ownership(monkeypatch):
    config = configuration(monkeypatch)
    calls = []
    web = SimpleNamespace(engine=object(), close=lambda: calls.append("web closed"))
    stopped = Event(); stopped.set()
    with pytest.raises(RuntimeError, match="ownership retained"):
        run(stopped, load_credentials_fn=lambda: None, start_business_app_fn=lambda **kwargs: web,
            push_config=config, create_push_runtime_fn=lambda received: Push(received.engine, calls, True))
    assert calls == ["push started", "push closed"]


def test_wrong_engine_fails_before_dispatch_and_closes_web(monkeypatch):
    config = configuration(monkeypatch)
    calls = []
    web = SimpleNamespace(engine=object(), close=lambda: calls.append("web closed"))
    with pytest.raises(ValueError, match="sharing the business engine"):
        run(Event(), load_credentials_fn=lambda: None, start_business_app_fn=lambda **kwargs: web,
            push_config=config, create_push_runtime_fn=lambda received: Push(object(), calls))
    assert calls == ["web closed"]


def test_job_owner_receives_same_outbox_and_stops_before_push(monkeypatch):
    from mobile_app.production_business_runtime import ProductionJobHandoff
    from mobile_app.production_job_callbacks import BusinessJobServices

    config = configuration(monkeypatch)
    monkeypatch.setenv("INVENTORYIQ_JOBS_ENABLED", "1")
    monkeypatch.setenv("INVENTORYIQ_JOBS_SCOPE", "production_prepared")
    calls = []
    web = SimpleNamespace(engine=object(), close=lambda: calls.append("web closed"))
    push = Push(web.engine, calls)

    def build(received_web, *, handoff, services, push_outbox):
        assert received_web is web and push_outbox is push.outbox
        return SimpleNamespace(start=lambda: calls.append("jobs started"),
                               close=lambda: calls.append("jobs closed"))

    monkeypatch.setattr("mobile_app.production_business_runtime.build_prepared_job_runtime", build)
    stopped = Event(); stopped.set()
    run(stopped, load_credentials_fn=lambda: None, start_business_app_fn=lambda **kwargs: web,
        push_config=config, create_push_runtime_fn=lambda received: push,
        production_handoff=ProductionJobHandoff(old_owner_stopped=True,
            jobs_to_start=frozenset({"inventory_daily"})),
        production_services=BusinessJobServices(lambda: None, lambda: None, lambda: None, lambda *a, **k: None))
    assert calls == ["push started", "jobs started", "jobs closed", "push closed", "web closed"]


def test_push_start_failure_closes_without_starting_jobs(monkeypatch):
    config = configuration(monkeypatch)
    calls = []
    web = SimpleNamespace(engine=object(), close=lambda: calls.append("web closed"))
    push = Push(web.engine, calls)

    def start():
        raise RuntimeError("ownership unavailable")

    push.start = start
    with pytest.raises(RuntimeError, match="ownership unavailable"):
        run(Event(), load_credentials_fn=lambda: None, start_business_app_fn=lambda **kwargs: web,
            push_config=config, create_push_runtime_fn=lambda received: push)
    assert calls == ["push closed", "web closed"]
