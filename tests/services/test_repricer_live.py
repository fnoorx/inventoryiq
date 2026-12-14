from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from services.repricer_live import apply_live_prices
from services.repricer_log import COMPLETED, RepricerLog, RunRecord
from services.repricer_run import preview_repricer
from services.repricer_run import run_repricer
from services.stockx_selling import StockxSellingReader
from tests.services.test_repricer_run import FakeReader, linked, payout
from tests.services.test_repricer_shadow_run import sheet
from tests.services.test_repricer_target import listing, market


LISTING_ID = "11111111-1111-4111-8111-111111111111"
OPERATION_ID = "22222222-2222-4222-8222-222222222222"
NOW = datetime(2026, 10, 14, 13, tzinfo=timezone.utc)


class Repository:
    def __init__(self, unit):
        self.unit = unit

    def list_units(self):
        return [self.unit]

    def get(self, inventory_id):
        return self.unit if inventory_id == self.unit.inventory_id else None


class LiveReader(FakeReader):
    def __init__(self, *, failure=None, stale=False, pending=False):
        super().__init__(
            [replace(listing(LISTING_ID, "150"), updated_at="2026-10-14T12:00:00Z")],
            market(standard=("139", "140")), payouts={LISTING_ID: payout("127.50")},
        )
        self.failure, self.stale, self.pending = failure, stale, pending
        self.patches = []

    def fresh_market_data(self, product_id, variant_id):
        self._count()
        return self.market_data_by_key[(product_id, variant_id)]

    def listing(self, listing_id):
        self._count()
        amount = "149" if self.stale else "139" if self.patches else "150"
        return {
            "listingId": listing_id, "status": "ACTIVE", "amount": amount,
            "currencyCode": "CAD", "inventoryType": "STANDARD",
            "product": {"productId": "P1", "styleId": "ZZ0001-903", "productName": "ModelA Low"},
            "variant": {"variantId": "V1", "variantValue": "10"},
            "updatedAt": "2026-10-14T12:00:00Z",
            "lastOperation": {"operationId": OPERATION_ID, "operationStatus": "SUCCEEDED"},
        }

    def update_listing_once(self, listing_id, amount):
        self._count()
        self.patches.append((listing_id, amount))
        if self.failure:
            raise RuntimeError("response lost")
        return {"operationId": OPERATION_ID, "operationStatus":
                "PENDING" if self.pending else "SUCCEEDED"}

    def listing_operation(self, listing_id, operation_id):
        self._count()
        return {"listingId": listing_id, "operationId": operation_id,
                "operationType": "UPDATE", "operationStatus": "PENDING"}


def prepared_case(tmp_path, reader=None):
    reader = reader or LiveReader()
    repo = Repository(linked("INV-000001", LISTING_ID))
    preview = preview_repricer(reader=reader, repository=repo)
    assert preview.decisions[0].action == "would_lower"
    log = RepricerLog(tmp_path / "inventory.db")
    log.save_run(RunRecord("run-1", "schedule", "2026-10-14", NOW.isoformat(),
                           NOW.isoformat(), COMPLETED, reader.requests_made, None, "live"),
                 preview.records())
    return reader, repo, preview, log


def apply(reader, repo, preview, log, target_sheet=None):
    return apply_live_prices(
        run_id="run-1", preview=preview, reader=reader, repository=repo,
        sheet=target_sheet or sheet("INV-000001"), log=log,
        should_stop=lambda: None, now=lambda: NOW, sleep=lambda _: None,
    )


def test_live_update_is_confirmed_only_after_fresh_checks_and_listing_verification(tmp_path):
    reader, repo, preview, log = prepared_case(tmp_path)
    outcomes = apply(reader, repo, preview, log)
    assert [(o.status, o.old, o.proposed) for o in outcomes] == [
        ("confirmed", Decimal("150"), Decimal("139"))]
    assert reader.patches == [(LISTING_ID, Decimal("139"))]
    row = log.decisions("run-1")[0]
    assert row["live_status"] == "confirmed" and row["live_operation_id"] == OPERATION_ID
    assert log.live_drop_today(LISTING_ID, NOW) == Decimal("11")


@pytest.mark.parametrize("reader", [LiveReader(stale=True), LiveReader(failure=True), LiveReader(pending=True)])
def test_stale_or_uncertain_updates_never_get_a_second_patch(tmp_path, reader):
    reader, repo, preview, log = prepared_case(tmp_path, reader)
    first = apply(reader, repo, preview, log)
    if reader.stale:
        assert first[0].status == "held" and reader.patches == []
        return
    assert first[0].status in {"uncertain", "submitted"}
    assert len(reader.patches) == 1
    assert log.decisions("run-1")[0]["live_status"] == first[0].status
    with pytest.raises(RuntimeError, match="unresolved"):
        log.live_drop_today(LISTING_ID, NOW)


def test_duplicate_sheet_id_and_changed_cost_hold_without_patch(tmp_path):
    reader, repo, preview, log = prepared_case(tmp_path)
    assert apply(reader, repo, preview, log, sheet("INV-000001", "INV-000001"))[0].status == "held"
    assert reader.patches == []

    reader, repo, preview, log = prepared_case(tmp_path / "other")
    repo.unit = replace(repo.unit, total_cost=Decimal("60"))
    assert apply(reader, repo, preview, log)[0].status == "held"
    assert reader.patches == []


def test_confirmed_drop_today_can_exhaust_the_daily_limit_before_another_patch(tmp_path):
    reader, repo, preview, log = prepared_case(tmp_path)
    log.save_run(RunRecord("earlier", "schedule", "2026-10-14", NOW.isoformat(),
                           NOW.isoformat(), COMPLETED, 0, None, "live"), preview.records())
    log.set_live_status("earlier", LISTING_ID, None, "prepared")
    log.set_live_status("earlier", LISTING_ID, "prepared", "submitted", operation_id=OPERATION_ID)
    log.set_live_status("earlier", LISTING_ID, "submitted", "confirmed")
    assert log.live_drop_today(LISTING_ID, NOW) == Decimal("11")
    outcome = apply(reader, repo, preview, log)[0]
    assert outcome.status == "held"
    assert "daily limit" in outcome.note
    assert reader.patches == []


def test_stop_switch_holds_before_patch(tmp_path):
    reader, repo, preview, log = prepared_case(tmp_path)
    log.set_enabled(False, "operator")
    outcome = apply_live_prices(
        run_id="run-1", preview=preview, reader=reader, repository=repo,
        sheet=sheet("INV-000001"), log=log,
        should_stop=lambda: "the repricer was stopped" if not log.switch().enabled else None,
        now=lambda: NOW, sleep=lambda _: None,
    )[0]
    assert outcome.status == "held" and "stopped" in outcome.note
    assert reader.patches == []


def test_patch_uses_one_cad_request_and_rejects_bad_id():
    calls = []

    class Response:
        status_code = 200

        def json(self):
            return {"listingId": LISTING_ID, "operationId": OPERATION_ID,
                    "operationType": "UPDATE", "operationStatus": "PENDING"}

    reader = StockxSellingReader(max_requests=2, patch=lambda *a, **kw: calls.append((a, kw)) or Response(),
                                 headers=lambda: {})
    reader.update_listing_once(LISTING_ID, Decimal("139"))
    assert len(calls) == 1
    assert calls[0][1]["json"] == {"amount": "139", "currencyCode": "CAD"}
    with pytest.raises(ValueError):
        reader.update_listing_once("not-an-id", Decimal("138"))
    assert len(calls) == 1


def test_live_mode_requires_scheduled_aws_standalone(monkeypatch):
    monkeypatch.setenv("INVENTORYIQ_RUNTIME", "standalone")
    monkeypatch.setenv("CREDENTIALS_BACKEND", "aws")
    with pytest.raises(ValueError, match="scheduled AWS standalone"):
        run_repricer("manual", live=True)
    monkeypatch.setenv("INVENTORYIQ_RUNTIME", "worker")
    with pytest.raises(ValueError, match="scheduled AWS standalone"):
        run_repricer("schedule", live=True)
