"""Manual app requests rehearse only fake jobs in a separate test database."""

from threading import Event
import time
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select

from mobile_app.job_scheduler import JobResult
from mobile_app.manual_jobs import ACTIONS, IsolatedManualJobs
from mobile_app.preview_auth import protect_preview
from mobile_app.server import create_app
from services.database_tables import activity_events, metadata


OWNER = "approved-test-owner"
PRIVATE = "Bearer SECRET customer@example.com https://provider.invalid/private"


@pytest.fixture
def storage(tmp_path):
    path = tmp_path / "manual-jobs.sqlite3"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    metadata.create_all(engine)
    try:
        yield engine, path
    finally:
        engine.dispose()


def controller(storage, callback):
    engine, path = storage
    return IsolatedManualJobs(engine=engine, scope="isolated_test", test_database_path=path,
                              callbacks={name: callback for name in ACTIONS})


def finished(jobs, request_id, owner=OWNER):
    for _ in range(200):
        result = jobs.status(owner=owner, request_id=request_id)
        if result["status"] != "running":
            return result
        time.sleep(0.005)
    raise AssertionError("Synthetic manual job did not finish")


def test_same_request_runs_once_and_is_recovered_after_new_instance(storage):
    entered, release = Event(), Event()
    calls = []

    def fake():
        calls.append(1)
        entered.set()
        assert release.wait(2)
        return JobResult("succeeded", summary=PRIVATE, detail="Recorded sales: 1")

    jobs = controller(storage, fake)
    request_id = uuid4().hex
    try:
        first = jobs.submit(owner=OWNER, action="stockx_orders", request_id=request_id)
        assert first["status"] == "running" and entered.wait(2)
        assert jobs.submit(owner=OWNER, action="stockx_orders", request_id=request_id)["status"] == "running"
        release.set()
        assert finished(jobs, request_id) == {"request_id": request_id, "status": "succeeded",
                                              "detail": "Recorded sales: 1"}
    finally:
        release.set()
        jobs.close()
    restarted = controller(storage, lambda: pytest.fail("A saved manual request must not replay"))
    try:
        assert restarted.submit(owner=OWNER, action="stockx_orders", request_id=request_id)["status"] == "succeeded"
        assert calls == [1]
        assert restarted.status(owner="another-owner", request_id=request_id) is None
        with pytest.raises(ValueError, match="another job"):
            restarted.submit(owner=OWNER, action="inventory_daily", request_id=request_id)
        with storage[0].connect() as connection:
            events = connection.execute(select(activity_events)).mappings().all()
        assert len(events) == 2 and PRIVATE not in repr(events)
    finally:
        restarted.close()


def test_two_order_sync_requests_use_one_fake_sheet_callback_at_a_time(storage):
    entered, release = Event(), Event()
    fake_orders = ["synthetic-order-1"]
    fake_sheet = set()
    calls = []

    def fake_sync():
        calls.append("start")
        if len(fake_sheet) == 0:
            entered.set()
            assert release.wait(2)
        before = len(fake_sheet)
        fake_sheet.update(fake_orders)
        calls.append("finish")
        return (JobResult("succeeded", detail="Recorded sales: 1") if len(fake_sheet) > before
                else JobResult("skipped", detail="Recorded sales: 0"))

    jobs = controller(storage, fake_sync)
    first, second = uuid4().hex, uuid4().hex
    try:
        jobs.submit(owner=OWNER, action="stockx_orders", request_id=first)
        assert entered.wait(2)
        jobs.submit(owner=OWNER, action="stockx_orders", request_id=second)
        assert calls == ["start"]
        release.set()
        assert finished(jobs, first)["status"] == "succeeded"
        assert finished(jobs, second)["status"] == "skipped"
        assert calls == ["start", "finish", "start", "finish"]
        assert fake_sheet == {"synthetic-order-1"}
    finally:
        release.set()
        jobs.close()


def test_provider_error_is_generic_and_interrupted_claim_is_never_replayed(storage):
    def failing():
        raise RuntimeError(PRIVATE)

    jobs = controller(storage, failing)
    request_id = uuid4().hex
    try:
        jobs.submit(owner=OWNER, action="repricer_shadow", request_id=request_id)
        assert finished(jobs, request_id)["status"] == "failed"
        with storage[0].connect() as connection:
            assert PRIVATE not in repr(connection.execute(select(activity_events)).all())
    finally:
        jobs.close()

    interrupted = uuid4().hex
    with storage[0].begin() as connection:
        connection.execute(activity_events.insert().values(
            event_key=f"manual:{interrupted}:started", kind="manual.inventory_daily",
            status="started", severity="info", title="Manual test job started",
            summary="A manual isolated test job was requested.",
            detail=f"Owner: {OWNER}\nAction: inventory_daily", action_url="/activity",
            occurred_at="2026-11-14T12:00:00+00:00"))
    recovered = controller(storage, lambda: pytest.fail("An interrupted job must not replay"))
    try:
        assert recovered.status(owner=OWNER, request_id=interrupted)["status"] == "needs_review"
        assert recovered.submit(owner=OWNER, action="inventory_daily", request_id=interrupted)["status"] == "needs_review"
    finally:
        recovered.close()


def test_invalid_identity_and_storage_never_invoke_callback(storage, tmp_path):
    calls = []
    jobs = controller(storage, lambda: calls.append(1) or JobResult("succeeded"))
    try:
        for kwargs in (
            dict(owner=OWNER, action="unknown", request_id=uuid4().hex),
            dict(owner="customer@example.com", action="stockx_orders", request_id=uuid4().hex),
            dict(owner=OWNER, action="stockx_orders", request_id="not-a-uuid"),
        ):
            with pytest.raises(ValueError):
                jobs.submit(**kwargs)
        assert calls == []
    finally:
        jobs.close()
    with pytest.raises(ValueError):
        IsolatedManualJobs(engine=storage[0], scope="production", test_database_path=storage[1],
                           callbacks={name: lambda: None for name in ACTIONS})
    with pytest.raises(ValueError):
        IsolatedManualJobs(engine=storage[0], scope="isolated_test",
                           test_database_path=tmp_path / "different.sqlite3",
                           callbacks={name: lambda: None for name in ACTIONS})


def test_preview_route_requires_signin_https_origin_and_csrf(storage):
    calls = []
    jobs = controller(storage, lambda: calls.append(1) or JobResult("succeeded", detail="Recorded sales: 1"))
    origin = "https://localhost"
    headers = {"Origin": origin, "X-Scan-Request": "1"}
    app = create_app(manual_jobs=jobs)
    protect_preview(app, "123456")
    unsigned = app.test_client()
    assert unsigned.get("/api/operations/manual/config", base_url=origin, headers=headers).status_code == 401
    client = app.test_client()
    with client.session_transaction(base_url=origin) as state:
        state["authenticated_at"] = time.time()
    try:
        config = client.get("/api/operations/manual/config", base_url=origin, headers=headers).get_json()
        assert config["enabled"] is True and set(config["actions"]) == ACTIONS
        token = config["csrf_token"]
        request_id = uuid4().hex
        payload = {"scope": "isolated_test", "request_id": request_id}
        route = "/api/operations/manual/stockx_orders"
        assert client.post(route, base_url=origin, headers={**headers, "Origin": "https://evil.test",
               "X-CSRF-Token": token}, json=payload).status_code == 403
        assert client.post(route, base_url=origin, headers=headers, json=payload).status_code == 403
        assert client.post(route, base_url=origin, headers={**headers, "X-CSRF-Token": token},
                           json={**payload, "live": True}).status_code == 400
        accepted = client.post(route, base_url=origin, headers={**headers, "X-CSRF-Token": token},
                               json=payload)
        assert accepted.status_code == 202
        assert finished(jobs, request_id, owner="preview-owner")["status"] == "succeeded"
        saved = client.get(f"/api/operations/manual/{request_id}", base_url=origin, headers=headers)
        assert saved.get_json()["detail"] == "Recorded sales: 1"
        assert calls == [1]
        assert unsigned.get(f"/api/operations/manual/{request_id}", base_url=origin,
                            headers=headers).status_code == 401
        with pytest.raises(ValueError, match="isolated test"):
            create_app(inventory_mode="business_readonly", manual_jobs=jobs)
    finally:
        jobs.close()
