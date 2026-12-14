from types import SimpleNamespace

from decimal import Decimal

from mobile_app.activity import ActivityBrowser
from mobile_app.job_adapters import order_sync_result
from services.activity_events import ActivityStore
from services.sheet_unit_writer import SheetWriteResult
from services.stockx_order_sheet_sync import StockxOrderSyncResult
from tests.mobile_app.test_business_operations import Env, HEADERS, ORIGIN
from tests.services.test_stockx_order_sheet_sync import COLUMN, FakeSheet, HEADERS as SHEET_HEADERS, add_unit, sheet_from


NUMBER = "SX-12345"
PATH = f"/api/operations/stockx-order/{NUMBER}"


def scenario(tmp_path):
    order = {"orderNumber": NUMBER, "status": "PAYOUTCOMPLETED", "currencyCode": "CAD", "inventoryType": "STANDARD",
             "createdAt": "2026-12-04T03:00:00Z", "listingId": None,
             "product": {"styleId": "SH-100", "productName": "Example shoe"},
             "variant": {"variantValue": "10"}, "payout": {"totalPayout": "142.25", "currencyCode": "CAD"}}
    # The fake exposes only a read method. A StockX write would fail this scenario.
    sheet = FakeSheet([SHEET_HEADERS])
    env = Env(tmp_path, sheet=sheet, reader=SimpleNamespace(order=lambda number: order))
    add_unit(env.repository, 1, "Inventory", style="SH-100", size="10", price=100)
    add_unit(env.repository, 2, "Inventory", style="SH-100", size="9", price=100)
    sheet.rows = sheet_from(env.repository).rows
    for index, row in enumerate(sheet.rows[1:], 1):
        row[COLUMN["Total Cost"]] = str(env.repository.get(f"INV-{index:06}").total_cost)
    mapped = order_sync_result(StockxOrderSyncResult(sheet_retry=SheetWriteResult(), unmatched=[
        {"order_number": NUMBER, "style_code": "SH-100", "size": "10", "reason": "could not read"},
    ]))
    ActivityStore(env.repository.engine).record(event_key="order-issue", kind="stockx_orders", status=mapped.status,
        severity="warning", title="Order sync needs review", summary=mapped.summary, detail=mapped.detail)
    return env, order


def test_reviewed_order_links_one_exact_pair_and_replays_safely(tmp_path):
    env, _ = scenario(tmp_path)
    browser = ActivityBrowser(env.repository.engine)
    features = {"stockx_order_review"}
    assert browser.counts(action_features=features)["attention_count"] == 1
    assert env.app.test_client().get(PATH, base_url=ORIGIN, headers=HEADERS).status_code == 401
    state = env.get(PATH).json
    assert state["order"]["sale_date"] == "2026-12-03" and state["order"]["payout"] == "142.25"
    assert [pair["inventory_id"] for pair in state["pairs"]] == ["INV-000001"]
    assert env.post(f"{PATH}/review", {"inventory_id": "INV-000002"}).status_code == 409
    selected = {"inventory_id": "INV-000001"}
    review = env.post(f"{PATH}/review", selected).json
    confirm = {**selected, "review_token": review["review_token"]}
    assert env.post(f"{PATH}/confirm", confirm, headers=HEADERS).status_code == 403
    assert env.repository.get("INV-000001").status == "Inventory" and not env.sheet.batch_updates

    saved = env.post(f"{PATH}/confirm", confirm)
    assert saved.json == {"saved": {"inventory_id": "INV-000001", "sheet_pending": False}}
    assert env.post(f"{PATH}/confirm", confirm).json == saved.json and len(env.sheet.batch_updates) == 1
    unit = env.repository.get("INV-000001")
    assert (unit.status, unit.order_number, unit.payout) == ("Sold", NUMBER, Decimal("142.25"))
    assert env.sheet.cell("INV-000001", "Order Number") == NUMBER
    assert env.repository.get("INV-000002").status == "Inventory"
    assert browser.counts(action_features=features)["attention_count"] == 0


def test_changed_stockx_payout_requires_a_fresh_review_and_sheet_failure_is_separate(tmp_path):
    env, order = scenario(tmp_path)
    entry = {"inventory_id": "INV-000001"}
    review = env.post(f"{PATH}/review", entry).json
    order["payout"]["totalPayout"] = "140.00"
    assert env.post(f"{PATH}/confirm", {**entry, "review_token": review["review_token"]}).status_code == 409
    assert env.repository.get("INV-000001").order_number is None and not env.sheet.batch_updates
    review = env.post(f"{PATH}/review", entry).json
    env.sheet.fail_writes = 1
    saved = env.post(f"{PATH}/confirm", {**entry, "review_token": review["review_token"]}).json["saved"]
    assert saved == {"inventory_id": "INV-000001", "sheet_pending": True}
    assert env.repository.get("INV-000001").order_number == NUMBER
    assert "stockx-order-sheet:SX-12345" in env.events()


def test_order_already_in_the_sheet_cannot_be_linked_to_another_pair(tmp_path):
    env, _ = scenario(tmp_path)
    env.sheet.rows[2][COLUMN["Order Number"]] = NUMBER
    blocked = env.post(f"{PATH}/review", {"inventory_id": "INV-000001"})
    assert blocked.status_code == 409 and "already appears" in blocked.json["error"]
    assert not env.sheet.batch_updates and env.repository.get("INV-000001").order_number is None
