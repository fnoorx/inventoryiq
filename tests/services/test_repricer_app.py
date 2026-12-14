from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from services import repricer_run
from services.database_tables import repricer_control_changes
from services.repricer_app import _existing_run
from services.repricer_app import (
    RepricerControls, RequestConflict, StaleControl, confirm_active, recheck_attempt,
    review_active, review_key, run_scheduled_slot, scheduled_slot_request_id,
)
from services.repricer_log import RepricerLog
from tests.services.test_repricer_live import LISTING_ID, LiveReader, Repository
from tests.services.test_repricer_run import linked
from tests.services.test_repricer_shadow_run import sheet


NOW = datetime(2026, 10, 14, 13, tzinfo=timezone.utc)
REVIEW, CONFIRM, OTHER = "a" * 32, "b" * 32, "c" * 32


def case(tmp_path, reader=None):
    log = RepricerLog(tmp_path / "inventory.db")
    return (reader or LiveReader(), Repository(linked("INV-000001", LISTING_ID)),
            sheet("INV-000001"), log, RepricerControls(log))


def reviewed(tmp_path, reader=None):
    reader, repo, target, log, controls = case(tmp_path, reader)
    items = review_active(REVIEW, reader=reader, repository=repo, sheet=target, log=log, now=NOW)
    return reader, repo, target, log, controls, items


def confirm(reader, repo, target, log, controls, items, request_id=CONFIRM):
    return confirm_active(request_id, review_run_id=REVIEW, reviewed={review_key(item) for item in items},
                          reader=reader, repository=repo, sheet=target, log=log, controls=controls,
                          now=NOW, sleep=lambda _: None)


def test_defaults_are_ghost_and_pause_follows_the_legacy_switch(tmp_path):
    _, _, _, log, controls = case(tmp_path)
    state = controls.state()
    assert (state["schedule_mode"], state["schedule_mode_source"], state["paused"]) == ("ghost", "default", False)
    log.set_enabled(False, "owner")
    assert controls.state()["paused"] is True and controls.state()["pause_source"] == "legacy_switch"
    assert controls.active_block_reason() == "Active repricing is paused."


def test_each_change_needs_the_reviewed_version_and_is_journaled(tmp_path):
    _, _, _, log, controls = case(tmp_path)
    result = controls.change("schedule_mode", "active", expected_version=0, request_id=REVIEW, changed_by="owner")
    assert result["version"] == 1 and result["old_value"] == "ghost"
    assert controls.change("schedule_mode", "active", expected_version=0, request_id=REVIEW,
                           changed_by="owner")["repeated"] is True
    with pytest.raises(RequestConflict):
        controls.change("schedule_mode", "off", expected_version=0, request_id=REVIEW, changed_by="owner")
    with pytest.raises(StaleControl):
        controls.change("schedule_mode", "off", expected_version=0, request_id=CONFIRM, changed_by="owner")
    with pytest.raises(ValueError):
        controls.change("schedule_mode", "live", expected_version=1, request_id=OTHER, changed_by="owner")
    controls.change("pause", "paused", expected_version=0, request_id=OTHER, changed_by="owner")
    state = controls.state()
    assert (state["schedule_mode"], state["paused"], state["pause_source"]) == ("active", True, "app")
    with log.engine.connect() as connection:
        rows = connection.execute(select(repricer_control_changes)).mappings().all()
    assert {(row["name"], row["old_value"], row["new_value"]) for row in rows} == {
        ("schedule_mode", "ghost", "active"), ("pause", "running", "paused")}


def test_review_writes_nothing_and_confirm_applies_only_the_reviewed_decrease(tmp_path):
    reader, repo, target, log, controls, items = reviewed(tmp_path)
    assert [(item["current_ask"], item["proposed"]) for item in items] == [("150.00", "139.00")]
    assert reader.patches == [] and target.rows == sheet("INV-000001").rows
    assert (_existing_run(log, REVIEW)["trigger"], _existing_run(log, REVIEW)["mode"]) == ("app_active_review", "shadow")
    confirm(reader, repo, target, log, controls, items)
    assert reader.patches == [(LISTING_ID, Decimal("139"))]
    row = log.decisions(CONFIRM)[0]
    assert row["live_status"] == "confirmed"
    run = _existing_run(log, CONFIRM)
    assert (run["trigger"], run["mode"], run["status"]) == ("app_active", "live", "completed")
    assert run["requests_made"] == reader.requests_made - 3  # the review's three reads are its own
    used = reader.requests_made
    confirm(reader, repo, target, log, controls, items)  # repeated request: no new reads or writes
    assert reader.requests_made == used and len(reader.patches) == 1
    assert target.rows == sheet("INV-000001").rows


def test_pause_blocks_confirmation_before_any_read(tmp_path):
    reader, repo, target, log, controls, items = reviewed(tmp_path)
    controls.change("pause", "paused", expected_version=0, request_id=OTHER, changed_by="owner")
    used = reader.requests_made
    confirm(reader, repo, target, log, controls, items)
    assert reader.requests_made == used and reader.patches == []
    assert _existing_run(log, CONFIRM)["status"] == "skipped" and "paused" in _existing_run(log, CONFIRM)["note"]


def test_a_decrease_that_changed_since_review_is_held(tmp_path):
    reader, repo, target, log, controls, items = reviewed(tmp_path)
    changed = [dict(items[0], proposed="138.00")]
    confirm(reader, repo, target, log, controls, changed)
    assert reader.patches == []
    row = log.decisions(CONFIRM)[0]
    assert (row["action"], row["reason"], row["live_status"]) == ("hold", "changed_since_review", None)


def test_an_uncertain_write_blocks_all_active_writes_until_rechecked(tmp_path):
    reader, repo, target, log, controls, items = reviewed(tmp_path, LiveReader(failure=True))
    confirm(reader, repo, target, log, controls, items)
    assert len(reader.patches) == 1 and log.decisions(CONFIRM)[0]["live_status"] == "uncertain"
    assert controls.active_block_reason() == "A price change needs review before more Active writes."
    review_active(OTHER, reader=reader, repository=repo, sheet=target, log=log, now=NOW)
    confirm_active("d" * 32, review_run_id=OTHER, reviewed={review_key(i) for i in items}, reader=reader,
                   repository=repo, sheet=target, log=log, controls=controls, now=NOW, sleep=lambda _: None)
    assert len(reader.patches) == 1 and _existing_run(log, "d" * 32)["status"] == "skipped"
    # The listing now shows the proposed ask, but no operation ID was saved.
    seen = recheck_attempt(CONFIRM, LISTING_ID, reader=reader, log=log)
    assert (seen["observed"], seen["live_status"]) == ("new_ask_seen", "uncertain")
    stale = recheck_attempt(CONFIRM, LISTING_ID, reader=reader, log=log, accept_observed="old_ask_unchanged")
    assert (stale["observed"], stale["live_status"]) == ("new_ask_seen", "uncertain")
    assert controls.active_block_reason() is not None
    accepted = recheck_attempt(CONFIRM, LISTING_ID, reader=reader, log=log, accept_observed="new_ask_seen")
    assert accepted["live_status"] == "confirmed" and len(reader.patches) == 1
    assert controls.active_block_reason() is None
    assert log.live_drop_today(LISTING_ID, NOW) == Decimal("11")
    with pytest.raises(ValueError):
        recheck_attempt(CONFIRM, LISTING_ID, reader=reader, log=log)


def test_a_listing_is_not_started_without_budget_to_verify_it(tmp_path, monkeypatch):
    reader, repo, target, log, controls, items = reviewed(tmp_path)
    monkeypatch.setattr(repricer_run, "REPRICER_REQUEST_BUDGET", 5)
    confirm(reader, repo, target, log, controls, items)
    assert reader.patches == [] and log.decisions(CONFIRM)[0]["live_status"] == "held"


def test_recheck_records_a_definite_rejection_without_owner_input(tmp_path, monkeypatch):
    reader, repo, target, log, controls, items = reviewed(tmp_path, LiveReader(pending=True))
    confirm(reader, repo, target, log, controls, items)
    listing = reader.listing
    monkeypatch.setattr(reader, "listing", lambda listing_id: {**listing(listing_id), "amount": "150", "lastOperation": None})
    monkeypatch.setattr(reader, "listing_operation", lambda listing_id, operation_id: {
        "listingId": listing_id, "operationId": operation_id, "operationStatus": "FAILED",
    })
    result = recheck_attempt(CONFIRM, LISTING_ID, reader=reader, log=log)
    assert (result["observed"], result["live_status"]) == ("operation_failed", "failed")
    assert len(reader.patches) == 1 and controls.active_block_reason() is None


def test_manual_preview_clears_a_verified_attempt_without_sending_another_price(tmp_path, monkeypatch):
    reader, repo, target, log, controls, items = reviewed(tmp_path, LiveReader(pending=True))
    confirm(reader, repo, target, log, controls, items)
    assert log.decisions(CONFIRM)[0]["live_status"] == "submitted"
    listing = reader.listing
    monkeypatch.setattr(reader, "listing", lambda listing_id: {**listing(listing_id), "lastOperation": None})
    monkeypatch.setattr(reader, "listing_operation", lambda listing_id, operation_id: {
        "listingId": listing_id, "operationId": operation_id, "operationType": "UPDATE",
        "operationStatus": "SUCCEEDED",
    })
    review_active(OTHER, reader=reader, repository=repo, sheet=target, log=log, now=NOW)
    assert len(reader.patches) == 1
    assert controls.active_block_reason() is None and log.decisions(CONFIRM)[0]["live_status"] == "confirmed"
    assert _existing_run(log, OTHER)["requests_made"] >= 5


def test_recheck_verifies_with_one_listing_read_when_the_exact_update_is_present(tmp_path, monkeypatch):
    reader, repo, target, log, controls, items = reviewed(tmp_path, LiveReader(pending=True))
    confirm(reader, repo, target, log, controls, items)
    monkeypatch.setattr(reader, "listing_operation", lambda *_: pytest.fail("No second lookup needed"))
    result = recheck_attempt(CONFIRM, LISTING_ID, reader=reader, log=log)
    assert (result["observed"], result["live_status"], result["requests_made"]) == ("new_ask_verified", "confirmed", 1)
    assert controls.active_block_reason() is None and len(reader.patches) == 1


def test_recheck_keeps_an_exact_pending_operation_open(tmp_path, monkeypatch):
    reader, repo, target, log, controls, items = reviewed(tmp_path, LiveReader(pending=True))
    confirm(reader, repo, target, log, controls, items)
    listing = reader.listing
    monkeypatch.setattr(reader, "listing", lambda listing_id: {**listing(listing_id), "lastOperation": None})
    result = recheck_attempt(CONFIRM, LISTING_ID, reader=reader, log=log, accept_observed="new_ask_seen")
    assert (result["observed"], result["live_status"]) == ("unknown", "submitted")
    assert controls.active_block_reason() and len(reader.patches) == 1


def test_scheduled_slot_follows_the_saved_mode(tmp_path):
    _, _, _, log, controls = case(tmp_path)
    calls = []
    ghost = lambda request_id: calls.append(("ghost", request_id)) or "g"
    active = lambda gate: calls.append(("active", gate())) or "a"
    slot = "repricer_morning:2026-10-14"
    assert run_scheduled_slot(slot, controls=controls, ghost=ghost, active=active,
                              active_approved=True) == ("ghost", "g", None)
    assert calls == [("ghost", scheduled_slot_request_id(slot))]
    controls.change("schedule_mode", "active", expected_version=0, request_id=REVIEW, changed_by="owner")
    kind, _, held = run_scheduled_slot(slot, controls=controls, ghost=ghost, active=active, active_approved=False)
    assert kind == "ghost" and "not approved" in held
    assert run_scheduled_slot(slot, controls=controls, ghost=ghost, active=active,
                              active_approved=True) == ("active", "a", None)
    assert calls[-1] == ("active", None)
    controls.change("pause", "paused", expected_version=0, request_id=CONFIRM, changed_by="owner")
    kind, _, held = run_scheduled_slot(slot, controls=controls, ghost=ghost, active=active, active_approved=True)
    assert kind == "ghost" and held == "Active repricing is paused."
    controls.change("schedule_mode", "off", expected_version=1, request_id=OTHER, changed_by="owner")
    count = len(calls)
    assert run_scheduled_slot(slot, controls=controls, ghost=ghost, active=active,
                              active_approved=True) == ("off", None, None)
    assert len(calls) == count


def test_scheduled_run_write_gate_replaces_the_legacy_switch(tmp_path):
    _, _, _, log, _ = case(tmp_path)
    linked_calls = []
    result = repricer_run.run_repricer(
        log=log, write_gate=lambda: "Active repricing is paused.",
        link=lambda **kwargs: linked_calls.append(kwargs), reader=LiveReader(),
        repository=Repository(linked("INV-000001", LISTING_ID)), sheet=sheet("INV-000001"))
    assert result.status == "skipped" and result.note == "Active repricing is paused." and linked_calls == []
