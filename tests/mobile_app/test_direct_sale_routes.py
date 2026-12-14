"""The test sale API requires a preview session, origin and second confirmation."""

from dataclasses import asdict, replace
import time
from uuid import uuid4

from sqlalchemy import select

from mobile_app.activity import ActivityBrowser
from mobile_app.server import create_app
from mobile_app.direct_sales import CopiedSalesSheet
from services.database_tables import activity_events
from tests.mobile_app.test_direct_sales import HEADERS, ID, controller, isolated, sale


ORIGIN = "https://test.example"


def test_direct_sale_route_requires_a_signed_review_and_rejects_buyer_details(isolated, preview_workflow_headers):
    sales, copied_sheet, _ = controller(isolated)
    before = copied_sheet.get_all_values()
    app = create_app(catalog=None, direct_sales=sales)
    app.secret_key = "synthetic-test-secret"
    client = app.test_client()
    headers = preview_workflow_headers(client, "direct-sales", ORIGIN)
    payload = {"scope": "isolated_test", "sale": asdict(sale())}
    assert client.post("/api/direct-sales/review", base_url=ORIGIN,
                       json={"scope": "isolated_test", "sale": {**payload["sale"], "buyer_name": "Private"}},
                       headers=headers).status_code == 409
    assert copied_sheet.get_all_values() == before
    reviewed = client.post("/api/direct-sales/review", base_url=ORIGIN,
                           json=payload, headers=headers)
    assert reviewed.status_code == 200
    assert reviewed.json["preview"]["inventory_id"] == ID
    request_id = uuid4().hex
    confirm_payload = {**payload, "request_id": request_id,
                       "review_token": reviewed.json["review_token"]}
    assert client.post("/api/direct-sales/confirm", base_url=ORIGIN,
                       json={**confirm_payload, "review_token": "bad"},
                       headers=headers).status_code == 409
    result = client.post("/api/direct-sales/confirm", base_url=ORIGIN,
                         json=confirm_payload, headers=headers)
    assert result.status_code == 201
    assert result.json["inventory_id"] == ID and result.json["state"] == "sold"
    lookup = client.get(f"/api/direct-sales/requests/{request_id}", base_url=ORIGIN,
                        headers={"X-Scan-Request": "1"})
    assert lookup.status_code == 200 and lookup.json == result.json
    assert client.post("/api/direct-sales/confirm", base_url=ORIGIN,
                       json=confirm_payload, headers=headers).json == result.json


def test_exact_activity_payout_action_requires_same_origin_preview_session(isolated):
    sales, copied_sheet, _ = controller(isolated)
    before = copied_sheet.get_all_values()
    payout_pending = replace(sale(), net_received=None)
    review = sales.review(owner="preview-owner", sale=payout_pending)
    saved = sales.confirm(owner="preview-owner", sale=payout_pending, request_id=uuid4().hex,
                          review_token=review["review_token"])
    engine = isolated[0]
    with engine.connect() as connection:
        event_id = connection.scalar(select(activity_events.c.id).where(activity_events.c.kind == "sale.direct"))
    app = create_app(direct_sales=sales, activity_browser=ActivityBrowser(engine))
    app.secret_key = "synthetic-test-secret"
    client = app.test_client()
    event_url = f"/api/activity?event={event_id}"
    request_headers = {"X-Scan-Request": "1"}
    anonymous = client.get(event_url, base_url=ORIGIN, headers=request_headers).json["events"][0]
    assert anonymous["attention_action"]["status"] is None
    with client.session_transaction(base_url=ORIGIN) as session:
        session["authenticated_at"] = time.time()
    assert client.get(event_url, base_url=ORIGIN).json["events"][0]["attention_action"]["status"] is None
    action = client.get(event_url, base_url=ORIGIN, headers=request_headers).json["events"][0]["attention_action"]
    assert action == {"label": "Add payout", "path": f"/direct-sales?sale={saved['sale_id']}",
                      "status": "Sale saved. Payout pending.", "requires_resolution": True}
    assert copied_sheet.get_all_values() == before

    def attention():
        return client.get("/api/activity?view=attention", base_url=ORIGIN, headers=request_headers).json["events"]

    def count():
        return client.get("/api/activity/attention", base_url=ORIGIN, headers=request_headers).json["attention_count"]

    assert count() == 1 and [row["id"] for row in attention()] == [event_id]
    net = sales.review_net(owner="preview-owner", inventory_id=ID, net_received="173.00", sale_id=saved["sale_id"])
    sales.confirm_net(owner="preview-owner", inventory_id=ID, net_received="173.00", sale_id=saved["sale_id"],
                      request_id=uuid4().hex, review_token=net["review_token"])
    assert count() == 1 and attention()[0]["attention_action"]["label"] == "Review Sheet retry"
    retry = sales.review_sheet_retry(owner="preview-owner", inventory_id=ID)
    assert sales.confirm_sheet_retry(owner="preview-owner", inventory_id=ID, request_id=uuid4().hex,
                                    review_token=retry["review_token"])["mirror_state"] == "synced"
    assert count() == 0 and attention() == []
    history = client.get(event_url, base_url=ORIGIN, headers=request_headers).json["events"][0]
    assert history["attention_action"]["resolution_verified"] is True and history["read_at"] is None


def test_copied_sheet_retry_is_reviewed_and_idempotent(isolated, preview_workflow_headers):
    class FailingCopy(CopiedSalesSheet):
        fail = True

        def batch_update(self, updates, value_input_option):
            if self.fail:
                raise RuntimeError("synthetic copied Sheet failure")
            return super().batch_update(updates, value_input_option)

    copied = FailingCopy([HEADERS[:], [ID, "Inventory", "", "", "", "", "=E2-H2", "120.00"]])
    sales, _, _ = controller(isolated, sheet=copied)
    app = create_app(catalog=None, direct_sales=sales)
    app.secret_key = "synthetic-test-secret"
    client = app.test_client()
    headers = preview_workflow_headers(client, "direct-sales", ORIGIN)
    payload = {"scope": "isolated_test", "sale": asdict(sale())}
    reviewed = client.post("/api/direct-sales/review", base_url=ORIGIN,
                           json=payload, headers=headers).json
    saved_sale = client.post("/api/direct-sales/confirm", base_url=ORIGIN,
                             json={**payload, "request_id": uuid4().hex,
                                   "review_token": reviewed["review_token"]},
                             headers=headers)
    assert saved_sale.status_code == 201 and saved_sale.json["mirror_state"] == "needs_review"
    copied.fail = False
    retry = client.post("/api/direct-sales/sheet-retry/review", base_url=ORIGIN,
                        json={"scope": "isolated_test", "inventory_id": ID}, headers=headers)
    assert retry.status_code == 200 and retry.json["inventory_id"] == ID
    request_id = uuid4().hex
    body = {"scope": "isolated_test", "inventory_id": ID,
            "request_id": request_id, "review_token": retry.json["review_token"]}
    done = client.post("/api/direct-sales/sheet-retry/confirm", base_url=ORIGIN,
                       json=body, headers=headers)
    assert done.status_code == 201 and done.json["mirror_state"] == "synced"
    status = client.get(f"/api/direct-sales/sheet-retry/requests/{request_id}",
                        base_url=ORIGIN, headers={"X-Scan-Request": "1"})
    assert status.status_code == 200 and status.json == done.json
    assert client.post("/api/direct-sales/sheet-retry/confirm", base_url=ORIGIN,
                       json=body, headers=headers).json == done.json
