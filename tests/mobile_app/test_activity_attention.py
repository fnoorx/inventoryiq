"""Attention count, filtered browse, owner review and the routine daily digest (synthetic SQLite)."""

import time
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, func, select, text

from mobile_app.activity import ActivityBrowser
from mobile_app.activity_attention import ActivityNotFound, ActivityReviewer, describe_event
from mobile_app.activity_digest import (
    build_daily_digest, previous_toronto_day, record_daily_digest, toronto_day_bounds,
)
from mobile_app.business_auth import protect_business
from mobile_app.job_adapters import order_sync_result
from mobile_app.server import create_app
from mobile_app.stock import sqlite_reader
from services.activity_events import ActivityStore
from services.database_tables import activity_events, metadata, push_deliveries
from services.repricer_log import RepricerLog, RunRecord
from services.sheet_unit_writer import SheetWriteResult
from services.stockx_order_sheet_sync import StockxOrderSyncResult
from mobile_app.push_subscriptions import PushSubscriptionStore
from tests.mobile_app.test_push_delivery import subscription


def new_engine(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'activity.db').as_posix()}")
    metadata.create_all(engine)
    return engine


def add(store, key, status="succeeded", severity="info", kind="stockx_sync", **extra):
    return store.record(event_key=key, kind=kind, status=status, severity=severity,
                        title=f"Title {key}", summary=f"Summary {key}", **extra)


@pytest.fixture
def seeded(tmp_path):
    engine = new_engine(tmp_path)
    store = ActivityStore(engine)
    ids = {
        "quiet": add(store, "quiet")["id"],
        "skipped": add(store, "skipped", status="skipped")["id"],
        "started": add(store, "started", status="started")["id"],
        "warn_ok": add(store, "warn_ok", severity="warning")["id"],
        "failed": add(store, "failed", status="failed", severity="error")["id"],
        "review": add(store, "review", status="needs_review", severity="warning",
                      kind="sale.sheet_mirror", detail="Pairs: 2\nINV-000012 and INV-1234567 and INV-12",
                      action_url="/stock/INV-000099")["id"],
        "journal": add(store, "journal", status="failed", severity="error",
                       kind="inventory.edit_journal")["id"],
    }
    yield engine, ids
    engine.dispose()


def test_describe_event_ids_bounds_next_step_and_classification():
    base = dict(id=1, kind="repricer", status="needs_review", severity="warning", title="t",
                summary="See INV-000005.", detail="Run: abc\nINV-000012,INV-000012;INV-0012;xINV-000013\n\x00bad\x1b line\n" + "x" * 500,
                action_url="/stock/INV-000099", read_at=None)
    event = describe_event(base)
    # Only well-formed, de-duplicated permanent IDs, action URL first.
    assert event["inventory_ids"] == ["INV-000099", "INV-000005", "INV-000012"]
    assert all(len(line) <= 200 for line in event["detail_lines"])
    assert not any("\x00" in line or "\x1b" in line for line in event["detail_lines"])
    assert event["needs_attention"] is True and event["routine"] is False
    assert "Operations" in event["next_step"]
    many = describe_event({**base, "detail": "\n".join(f"INV-{n:06d}" for n in range(1, 60))})
    assert len(many["inventory_ids"]) == 25 and many["inventory_ids_more"] > 0
    assert len(many["detail_lines"]) == 30 and many["detail_lines_more"] == 29

    reviewed = describe_event({**base, "read_at": "2026-11-15T00:00:00.000+00:00"})
    assert reviewed["needs_attention"] is False and reviewed["next_step"] is not None
    quiet = describe_event({**base, "status": "succeeded", "severity": "info"})
    assert quiet["routine"] is True and quiet["next_step"] is None and quiet["needs_attention"] is False
    assert describe_event({**base, "status": "succeeded", "severity": "warning"})["routine"] is False
    assert describe_event({**base, "status": "skipped", "severity": "info"})["routine"] is True


def test_counts_and_filtered_browse_exclude_private_journals(seeded):
    engine, ids = seeded
    browser = ActivityBrowser(engine)
    assert browser.counts() == {"attention_count": 2, "routine_count": 3}
    everything = {row["id"] for row in browser.browse(limit=50)["events"]}
    assert ids["journal"] not in everything and ids["quiet"] in everything
    default = {row["id"] for row in browser.browse(limit=50, include_routine=False)["events"]}
    assert default == {ids["warn_ok"], ids["failed"], ids["review"]}
    attention = browser.browse(limit=50, view="attention")["events"]
    assert [row["id"] for row in attention] == [ids["review"], ids["failed"]]
    with pytest.raises(ValueError):
        browser.browse(view="nonsense")
    with pytest.raises(ValueError):
        browser.browse(include_routine="no")


def test_bulk_page_journals_are_hidden_from_activity_attention_and_digest(seeded):
    engine, _ = seeded
    store = ActivityStore(engine)
    routine = add(store, "bulk-page-routine", kind="catalogue.bulk_page")
    problem = add(store, "bulk-page-problem", kind="catalogue.bulk_page", status="needs_review", severity="warning")
    browser = ActivityBrowser(engine)
    assert browser.counts() == {"attention_count": 2, "routine_count": 3}
    assert {routine["id"], problem["id"]}.isdisjoint(row["id"] for row in browser.browse(limit=50)["events"])
    with pytest.raises(ActivityNotFound):
        ActivityReviewer(engine).mark_reviewed(problem["id"])
    assert build_daily_digest([at("2026-11-15T12:00:00.000+00:00", kind="catalogue.bulk_page")],
                              digest_date=date(2026, 11, 15)) is None


def test_attention_filter_paginates_by_cursor(seeded):
    engine, ids = seeded
    browser = ActivityBrowser(engine)
    first = browser.browse(limit=1, view="attention")
    assert [row["id"] for row in first["events"]] == [ids["review"]] and first["next_after"] == ids["review"]
    second = browser.browse(limit=1, view="attention", after=str(first["next_after"]))
    assert [row["id"] for row in second["events"]] == [ids["failed"]] and second["next_after"] is None


def test_repeats_share_one_attention_card_and_count_without_changing_history(tmp_path):
    engine = new_engine(tmp_path)
    store = ActivityStore(engine)

    def warning(key, detail):
        return store.record(event_key=key, kind="inventory_daily", status="needs_review", severity="warning",
                            title="Inventory sync needs review", summary="Check the saved result.", detail=detail,
                            action_url="/operations")

    unrelated = warning("different", "Missing Sheet column")
    older = warning("repeat-0", "Check inventory ID INV-000123")
    for i in range(1, 65):
        latest = warning(f"repeat-{i}", "Check inventory ID INV-000123")

    app = preview_app(engine)
    client = signed_in(app)
    counts = client.get("/api/activity/attention", base_url=ORIGIN).json
    assert counts["attention_count"] == 2
    first = client.get("/api/activity?view=attention&limit=1", base_url=ORIGIN).json
    assert [row["id"] for row in first["events"]] == [latest["id"]]
    second = client.get(f"/api/activity?view=attention&limit=1&after={first['next_after']}", base_url=ORIGIN).json
    assert [row["id"] for row in second["events"]] == [unrelated["id"]] and second["next_after"] is None

    headers = {"Origin": ORIGIN, "X-Scan-Request": "1", "X-CSRF-Token": counts["csrf_token"]}
    assert client.post(f"/api/activity/{latest['id']}/review", base_url=ORIGIN, headers=headers, json={}).status_code == 200
    assert client.get("/api/activity/attention", base_url=ORIGIN).json["attention_count"] == 1
    [original] = client.get(f"/api/activity?event={older['id']}", base_url=ORIGIN).json["events"]
    assert original["detail"] == "Check inventory ID INV-000123" and original["read_at"] is None
    again = warning("repeat-again", "Check inventory ID INV-000123")
    assert client.get("/api/activity?view=attention", base_url=ORIGIN).json["events"][0]["id"] == again["id"]


def test_stockx_order_repeats_group_by_exact_order_across_sync_runs(tmp_path):
    engine = new_engine(tmp_path)
    store = ActivityStore(engine)

    def order_run(key, kind, numbers, *, read_error=None, reason="no Inventory, Consigned or Pending unit"):
        mapped = order_sync_result(StockxOrderSyncResult(
            unmatched=[{"order_number": number, "style_code": "SH-100", "size": "10", "reason": reason}
                       for number in numbers], sheet_retry=SheetWriteResult(error=read_error),
        ))
        return store.record(event_key=key, kind=kind, status=mapped.status, severity="warning",
                            title="Order sync needs review", summary=mapped.summary, detail=mapped.detail)

    first = order_run("morning", "stockx_orders", ["SX-100", "SX-101"])
    mixed = order_run("midday", "stockx_orders", ["SX-100"], read_error="synthetic Sheet issue")
    latest = order_run("manual", "manual.stockx_orders", ["SX-100", "SX-102"], reason="could not read")
    browser = ActivityBrowser(engine)
    assert browser.counts()["attention_count"] == 3
    [new, extra, old] = browser.browse(view="attention")["events"]
    assert [row["id"] for row in (new, extra, old)] == [latest["id"], mixed["id"], first["id"]]
    assert "SX-100" in new["detail"] and "SX-102" in new["detail"]
    assert "SX-101" in old["detail"] and "SX-100" not in old["detail"]
    assert "Earlier Sheet updates need review." in extra["detail"] and "SX-100" not in extra["detail"]
    assert "SX-100" in browser.browse(event=str(first["id"]))["events"][0]["detail"]


def test_offline_scan_remains_a_task_until_a_later_completed_scan(tmp_path):
    engine = new_engine(tmp_path)
    store = ActivityStore(engine)
    scanner = "a" * 32
    waiting = add(store, f"feed:{scanner}:not_started", kind="feed.scan", status="skipped", severity="warning")
    client = signed_in(preview_app(engine))
    base = {"base_url": ORIGIN}
    counts = client.get("/api/activity/attention", **base).json
    assert counts["attention_count"] == 1
    [task] = client.get("/api/activity?view=attention", **base).json["events"]
    assert task["id"] == waiting["id"] and task["needs_attention"] and task["attention_action"]["waiting"]
    assert "disabled" in task["attention_action"]["status"]
    review_headers = {"X-Scan-Request": "1", "X-CSRF-Token": counts["csrf_token"], "Origin": ORIGIN}
    assert client.post(f"/api/activity/{waiting['id']}/review", headers=review_headers, json={}, **base).status_code == 409
    add(store, f"feed:{'b' * 32}:ack", kind="feed.scan", status="started")
    repeat = add(store, f"feed:{'c' * 32}:not_started", kind="feed.scan", status="skipped", severity="warning")
    assert client.get("/api/activity/attention", **base).json["attention_count"] == 1
    assert [row["id"] for row in client.get("/api/activity?view=attention", **base).json["events"]] == [repeat["id"]]
    add(store, f"feed:{'b' * 32}:result", kind="feed.scan", status="completed")
    assert client.get("/api/activity/attention", **base).json["attention_count"] == 0
    assert client.get("/api/activity?view=attention", **base).json["events"] == []
    [saved] = client.get(f"/api/activity?event={waiting['id']}", **base).json["events"]
    assert saved["attention_action"]["resolution_verified"] and saved["read_at"] is None


def test_price_checks_only_clear_the_exact_saved_run_after_verification(tmp_path):
    engine = new_engine(tmp_path)
    store = ActivityStore(engine)
    log = RepricerLog(engine.url.database)
    first, other = "a" * 32, "b" * 32
    recorded = "2026-11-15T12:00:00+00:00"
    for run in (first, other):
        log.save_run(RunRecord(run, "schedule", "2026-11-15", recorded, recorded, "completed", 1, None, "live"),
                     [{"listing_id": "same-listing", "action": "would_lower", "live_status": "uncertain"}])
    only_price = add(store, f"repricer.run:{first}", kind="repricer", status="needs_review",
                     detail="Suggested decreases: 1\nPrice verification only: 1")
    other_issues = add(store, f"repricer.run:{other}", kind="repricer", status="needs_review",
                      detail="Suggested decreases: 1\nFlagged listings: 1")
    browser = ActivityBrowser(engine)
    config = {"action_features": {"repricer_checks", "repricer_reports"}}
    pending = browser.browse(view="attention", **config)["events"]
    assert [row["attention_action"]["path"] for row in pending] == [
        f"/operations?check_run={other}", f"/operations?check_run={first}"]
    log.set_live_status(first, "same-listing", "uncertain", "failed",
                        note="Owner reviewed: old ask unchanged and no pending operation.")
    assert browser.counts(**config)["attention_count"] == 1
    assert [row["id"] for row in browser.browse(view="attention", **config)["events"]] == [other_issues["id"]]
    log.set_live_status(other, "same-listing", "uncertain", "confirmed")
    assert browser.counts(**config)["attention_count"] == 1
    [archived] = browser.browse(event=str(only_price["id"]), **config)["events"]
    assert archived["attention_action"]["resolution_verified"] is True and archived["read_at"] is None


def test_review_is_durable_idempotent_shared_and_keeps_the_event(seeded):
    engine, ids = seeded
    clock = [datetime(2026, 11, 16, 15, 0, tzinfo=timezone.utc)]
    reviewer = ActivityReviewer(engine, now=lambda: clock[0])
    first = reviewer.mark_reviewed(ids["failed"])
    assert first == {"id": ids["failed"], "reviewed_at": "2026-11-16T15:00:00.000+00:00", "already_reviewed": False}
    clock[0] += timedelta(hours=1)
    # A second device repeating the action gets the original time and changes nothing.
    again = ActivityReviewer(engine, now=lambda: clock[0]).mark_reviewed(ids["failed"])
    assert again == {**first, "already_reviewed": True}
    with engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(activity_events)) == 7
        assert connection.scalar(select(activity_events.c.read_at).where(
            activity_events.c.id == ids["failed"])) == first["reviewed_at"]
    browser = ActivityBrowser(engine)
    assert browser.counts()["attention_count"] == 1
    assert [row["id"] for row in browser.browse(view="attention")["events"]] == [ids["review"]]
    # Still listed in the full history, now marked reviewed.
    reviewed = [row for row in browser.browse(limit=50)["events"] if row["id"] == ids["failed"]][0]
    assert reviewed["read_at"] == first["reviewed_at"] and describe_event(reviewed)["needs_attention"] is False


def test_review_rejects_quiet_missing_journal_and_invalid_ids(seeded):
    engine, ids = seeded
    reviewer = ActivityReviewer(engine)
    with pytest.raises(ValueError, match="Only failed or needs-review"):
        reviewer.mark_reviewed(ids["quiet"])
    with pytest.raises(ActivityNotFound):
        reviewer.mark_reviewed(9999)
    with pytest.raises(ActivityNotFound):
        reviewer.mark_reviewed(ids["journal"])
    for bad in (0, -1, True, "3", None, 2 ** 70):
        with pytest.raises(ValueError):
            reviewer.mark_reviewed(bad)
    with engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(activity_events).where(
            activity_events.c.read_at.isnot(None))) == 0


ORIGIN = "https://preview.example"


def preview_app(engine, *, reviewer=True, read_engine=None):
    app = create_app(activity_browser=ActivityBrowser(read_engine or engine),
                     activity_reviewer=ActivityReviewer(engine) if reviewer else None)
    app.secret_key = "test-only"
    return app


def signed_in(app):
    client = app.test_client()
    with client.session_transaction(base_url=ORIGIN) as session:
        session["authenticated_at"] = time.time()
    return client


def test_attention_endpoint_and_filtered_list_contract(seeded):
    engine, ids = seeded
    client = signed_in(preview_app(engine))
    counts = client.get("/api/activity/attention", base_url=ORIGIN).get_json()
    assert counts["attention_count"] == 2 and counts["routine_count"] == 3
    assert counts["review_enabled"] is True and len(counts["csrf_token"]) >= 32
    assert client.get("/api/activity/attention?x=1", base_url=ORIGIN).status_code == 400

    listing = client.get("/api/activity?view=all&routine=0&limit=50", base_url=ORIGIN).get_json()
    assert {row["id"] for row in listing["events"]} == {ids["warn_ok"], ids["failed"], ids["review"]}
    review = [row for row in listing["events"] if row["id"] == ids["review"]][0]
    assert review["inventory_ids"] == ["INV-000099", "INV-000012", "INV-1234567"]  # INV-12 is not an ID.
    assert review["needs_attention"] is True and review["routine"] is False and review["next_step"]
    assert [row["id"] for row in client.get("/api/activity?view=attention", base_url=ORIGIN).get_json()["events"]] \
        == [ids["review"], ids["failed"]]
    # The older contract (no new parameters) still returns every visible event.
    assert len(client.get("/api/activity?limit=50", base_url=ORIGIN).get_json()["events"]) == 6
    for query in ("view=bad", "routine=2", "routine=1&routine=0", "other=1"):
        assert client.get(f"/api/activity?{query}", base_url=ORIGIN).status_code == 400


def test_attention_endpoint_without_reviewer_offers_no_token(seeded):
    engine, _ = seeded
    client = signed_in(preview_app(engine, reviewer=False))
    result = client.get("/api/activity/attention", base_url=ORIGIN).get_json()
    assert result["review_enabled"] is False and "csrf_token" not in result
    assert client.post("/api/activity/1/review", base_url=ORIGIN, json={}).status_code == 403


def test_exact_activity_alert_opens_only_that_event_and_keeps_history_private(seeded):
    engine, ids = seeded
    client = signed_in(preview_app(engine))
    listing = client.get(f"/api/activity?event={ids['review']}", base_url=ORIGIN).json
    assert listing["next_after"] is None
    [event] = listing["events"]
    assert event["id"] == ids["review"] and "event_key" not in event
    assert event["attention_action"] == {"label": "Open pair", "path": "/stock/INV-000099", "status": None}
    assert client.get(f"/api/activity?event={ids['quiet']}", base_url=ORIGIN).json["events"][0]["routine"]
    assert client.get(f"/api/activity?event={ids['journal']}", base_url=ORIGIN).json["events"] == []
    for query in ("event=", "event=0", "event=9007199254740992", "event=1&event=2", "event=1&after=2"):
        assert client.get(f"/api/activity?{query}", base_url=ORIGIN).status_code == 400


def test_review_route_requires_session_origin_header_and_csrf(seeded):
    engine, ids = seeded
    app = preview_app(engine)
    anonymous = app.test_client()
    assert anonymous.post(f"/api/activity/{ids['failed']}/review", base_url=ORIGIN, json={}).status_code == 401
    client = signed_in(app)
    token = client.get("/api/activity/attention", base_url=ORIGIN).get_json()["csrf_token"]
    url = f"/api/activity/{ids['failed']}/review"
    good = {"X-Scan-Request": "1", "Origin": ORIGIN, "X-CSRF-Token": token}
    for headers, base in (
        ({k: v for k, v in good.items() if k != "X-Scan-Request"}, ORIGIN),
        ({k: v for k, v in good.items() if k != "Origin"}, ORIGIN),
        ({**good, "Origin": "https://evil.example"}, ORIGIN),
        ({**good, "Sec-Fetch-Site": "cross-site"}, ORIGIN),
        ({**good, "X-CSRF-Token": "wrong"}, ORIGIN),
        ({k: v for k, v in good.items() if k != "X-CSRF-Token"}, ORIGIN),
        (good, "http://preview.example"),  # Not secure.
    ):
        assert client.post(url, base_url=base, headers=headers, json={}).status_code == 403
    with engine.connect() as connection:
        assert connection.scalar(select(activity_events.c.read_at).where(
            activity_events.c.id == ids["failed"])) is None
    for body in ({"extra": 1}, [], None):
        assert client.post(url, base_url=ORIGIN, headers=good, json=body).status_code == 400
    assert client.post(url + "?x=1", base_url=ORIGIN, headers=good, json={}).status_code == 400

    first = client.post(url, base_url=ORIGIN, headers=good, json={})
    assert first.status_code == 200 and first.get_json()["already_reviewed"] is False
    second = client.post(url, base_url=ORIGIN, headers=good, json={})
    assert second.status_code == 200 and second.get_json() == {**first.get_json(), "already_reviewed": True}
    assert client.post(f"/api/activity/{ids['quiet']}/review", base_url=ORIGIN, headers=good, json={}).status_code == 409
    assert client.post("/api/activity/9999/review", base_url=ORIGIN, headers=good, json={}).status_code == 404
    assert client.get("/api/activity/attention", base_url=ORIGIN).get_json()["attention_count"] == 1


def test_review_writes_through_its_own_engine_while_reads_use_read_only_connection(seeded, tmp_path):
    engine, ids = seeded
    reader = sqlite_reader(tmp_path / "activity.db").engine
    try:
        client = signed_in(preview_app(engine, read_engine=reader))
        token = client.get("/api/activity/attention", base_url=ORIGIN).get_json()["csrf_token"]
        headers = {"X-Scan-Request": "1", "Origin": ORIGIN, "X-CSRF-Token": token}
        assert client.post(f"/api/activity/{ids['review']}/review", base_url=ORIGIN, headers=headers, json={}).status_code == 200
        assert client.get("/api/activity/attention", base_url=ORIGIN).get_json()["attention_count"] == 1
    finally:
        reader.dispose()


def test_business_mode_review_uses_business_session_and_exact_origin(seeded):
    engine, ids = seeded
    origin = "https://inventory.example"
    app = create_app(activity_browser=ActivityBrowser(engine), activity_reviewer=ActivityReviewer(engine),
                     inventory_mode="business_readonly")
    protect_business(app, origin=origin, issuer="https://cognito-idp.ca-central-1.amazonaws.com/ca-central-1_Test",
                     client_id="ExampleClient123", allowed_emails=["owner@example.com"], session_key="x" * 64)
    client = app.test_client()
    url = f"/api/activity/{ids['failed']}/review"
    assert client.post(url, base_url=origin, json={}).status_code == 401
    with client.session_transaction(base_url=origin) as session:
        session["business_user"] = "approved-sub"
        session["business_until"] = 4_102_444_800
    token = client.get("/api/activity/attention", base_url=origin).get_json()["csrf_token"]
    good = {"X-Scan-Request": "1", "Origin": origin, "X-CSRF-Token": token}
    assert client.post(url, base_url=origin, headers={**good, "Origin": "https://evil.example"}, json={}).status_code == 403
    assert client.post(url, base_url=origin, headers={**good, "X-CSRF-Token": "x"}, json={}).status_code == 403
    assert client.post(url, base_url=origin, headers=good, json={}).status_code == 200


def test_activity_attention_missing_table_fails_closed(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'old.db').as_posix()}")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE inventory_units (inventory_id TEXT PRIMARY KEY)"))
    try:
        client = create_app(activity_browser=ActivityBrowser(engine)).test_client()
        response = client.get("/api/activity/attention")
        assert response.status_code == 503 and "not been activated" in response.get_json()["error"]
        assert create_app().test_client().get("/api/activity/attention").status_code == 503
    finally:
        engine.dispose()


# Digest -----------------------------------------------------------------------------------

def test_toronto_day_bounds_follow_daylight_saving():
    start, end = toronto_day_bounds(date(2026, 11, 1))  # Fall-back day is 25 hours long.
    assert (start, end) == (datetime(2026, 11, 1, 4, 0, tzinfo=timezone.utc),
                            datetime(2026, 11, 2, 5, 0, tzinfo=timezone.utc))
    start, end = toronto_day_bounds(date(2026, 3, 8))  # Spring-forward day is 23 hours long.
    assert end - start == timedelta(hours=23)
    # 01:30 UTC on 16 Nov is still 15 Nov evening in Toronto.
    assert previous_toronto_day(datetime(2026, 11, 16, 1, 30, tzinfo=timezone.utc)) == date(2026, 11, 14)
    with pytest.raises(ValueError):
        previous_toronto_day(datetime(2026, 11, 16))


def at(day_hour_utc, **fields):
    return {"kind": "stockx_sync", "status": "succeeded", "severity": "info",
            "occurred_at": day_hour_utc, **fields}


def test_build_digest_counts_only_routine_events_of_that_toronto_day():
    day = date(2026, 11, 15)
    events = [
        at("2026-11-15T05:00:00.000+00:00"),  # 00:00 Toronto, included.
        at("2026-11-15T14:00:00.000+00:00", status="skipped"),
        at("2026-11-15T15:00:00.000+00:00", status="completed", kind="catalogue.check"),
        at("2026-11-16T04:59:59.000+00:00"),  # 23:59 Toronto, included.
        at("2026-11-15T04:59:59.000+00:00"),  # Previous Toronto day.
        at("2026-11-16T05:00:00.000+00:00"),  # Next Toronto day.
        at("2026-11-15T12:00:00.000+00:00", status="failed", severity="error"),
        at("2026-11-15T12:00:00.000+00:00", severity="warning"),
        at("2026-11-15T12:00:00.000+00:00", status="started"),
        at("2026-11-15T12:00:00.000+00:00", kind="inventory.edit_journal"),
        at("2026-11-15T12:00:00.000+00:00", kind="activity.digest"),
        at("not a time"),
        at("2026-11-15T12:00:00.000"),  # Naive time is ignored.
    ]
    digest = build_daily_digest(events, digest_date=day)
    assert digest["event_key"] == "activity.digest:2026-11-15"
    assert (digest["kind"], digest["status"], digest["severity"]) == ("activity.digest", "completed", "info")
    assert digest["summary"] == "4 routine updates on 2026-11-15: 2 succeeded, 1 completed, 1 skipped."
    assert digest["detail"].splitlines() == [
        "Day (Toronto): 2026-11-15", "Routine updates: 4", "succeeded: 2", "completed: 1", "skipped: 1",
        "catalogue.check: 1", "stockx_sync: 3"]
    assert digest["action_url"] == "/activity"
    assert build_daily_digest([], digest_date=day) is None
    assert build_daily_digest([at("2026-11-15T12:00:00.000+00:00", status="failed")], digest_date=day) is None


def test_digest_never_copies_event_text_or_inventory_ids():
    events = [at("2026-11-15T15:00:00.000+00:00", title="Private product", summary="Sold INV-000123 for 19.99",
                 detail="customer@example.com")]
    digest = build_daily_digest(events, digest_date=date(2026, 11, 15))
    combined = "\n".join(str(v) for v in digest.values())
    assert "Private" not in combined and "INV-" not in combined and "customer" not in combined and "19.99" not in combined


def test_digest_groups_excess_kinds():
    events = [at("2026-11-15T15:00:00.000+00:00", kind=f"job.kind{n}") for n in range(11)]
    digest = build_daily_digest(events, digest_date=date(2026, 11, 15))
    assert digest["detail"].splitlines()[-1] == "other kinds: 3"
    assert len(digest["summary"]) <= 500


def stored_event(engine, key, hour, **fields):
    """Insert a row at an exact UTC time, bypassing the store's wall-clock stamp."""
    row = {"event_key": key, "kind": "stockx_sync", "status": "succeeded", "severity": "info",
           "title": "t", "summary": "s", "occurred_at": hour, **fields}
    with engine.begin() as connection:
        connection.execute(activity_events.insert().values(**row))


@pytest.fixture
def digest_setup(tmp_path):
    engine = new_engine(tmp_path)
    stored_event(engine, "a", "2026-11-15T15:00:00.000+00:00")
    stored_event(engine, "b", "2026-11-15T16:00:00.000+00:00", status="skipped")
    stored_event(engine, "fail", "2026-11-15T16:00:00.000+00:00", status="failed", severity="error")
    store = PushSubscriptionStore(engine)
    consenting, quiet = subscription("consenting"), subscription("quiet")
    store.upsert("owner-a", consenting)
    store.upsert("owner-a", quiet)
    store.upsert("owner-b", subscription("foreign"))
    store.set_routine("owner-a", consenting["endpoint"], True)
    yield engine
    engine.dispose()


NOW = datetime(2026, 11, 16, 14, 0, tzinfo=timezone.utc)


def delivery_rows(engine):
    with engine.connect() as connection:
        return connection.execute(select(push_deliveries)).mappings().all()


def test_record_daily_digest_queues_only_routine_consented_devices_and_is_idempotent(digest_setup):
    engine = digest_setup
    result = record_daily_digest(engine, owner="owner-a", now=NOW, routine_enabled=True)
    assert result["digest_date"] == "2026-11-15" and result["recorded"] is True and result["queued"] == 1
    rows = delivery_rows(engine)
    assert len(rows) == 1 and rows[0]["owner"] == "owner-a" and rows[0]["event_id"] == result["event_id"]
    # A late routine event does not change the recorded digest, and a rerun queues nothing new.
    stored_event(engine, "late", "2026-11-15T20:00:00.000+00:00")
    again = record_daily_digest(engine, owner="owner-a", now=NOW + timedelta(hours=2), routine_enabled=True)
    assert again == {**result, "recorded": False, "queued": 0}
    with engine.connect() as connection:
        digests = connection.execute(select(activity_events).where(
            activity_events.c.kind == "activity.digest")).mappings().all()
    assert len(digests) == 1 and digests[0]["summary"].startswith("2 routine updates on 2026-11-15")
    # The digest itself is routine, so it stays behind the toggle and out of attention.
    counts = ActivityBrowser(engine).counts()
    assert counts["attention_count"] == 1  # Only the unreviewed failed row.
    assert result["event_id"] in {row["id"] for row in ActivityBrowser(engine).browse(limit=50)["events"]}
    assert result["event_id"] not in {row["id"] for row in ActivityBrowser(engine).browse(
        limit=50, include_routine=False)["events"]}


def test_digest_without_routine_switch_records_but_never_queues(digest_setup):
    engine = digest_setup
    result = record_daily_digest(engine, owner="owner-a", now=NOW)
    assert result["recorded"] is True and result["queued"] == 0
    assert delivery_rows(engine) == []
    # Enabling later queues the already recorded digest exactly once, without a second event.
    later = record_daily_digest(engine, owner="owner-a", now=NOW, routine_enabled=True)
    assert later["recorded"] is False and later["queued"] == 1 and later["event_id"] == result["event_id"]


def test_digest_no_routine_events_records_nothing_and_foreign_owner_gets_nothing(digest_setup):
    engine = digest_setup
    empty = record_daily_digest(engine, owner="owner-a", now=NOW + timedelta(days=3), routine_enabled=True)
    assert empty == {"digest_date": "2026-11-18", "event_id": None, "recorded": False, "queued": 0}
    foreign = record_daily_digest(engine, owner="owner-b", now=NOW, routine_enabled=True)
    assert foreign["queued"] == 0 and foreign["recorded"] is True  # owner-b never opted into routine alerts.
    with pytest.raises(ValueError):
        record_daily_digest(engine, owner="owner-a", now=datetime(2026, 11, 16), routine_enabled=True)
    with pytest.raises(ValueError):
        record_daily_digest(engine, owner="owner-a", now=NOW, routine_enabled="yes")
