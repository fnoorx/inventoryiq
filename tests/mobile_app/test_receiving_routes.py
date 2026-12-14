"""Only an authenticated isolated preview can mark a physical pair received."""

from uuid import uuid4

from mobile_app.server import create_app
from tests.mobile_app.test_isolated_receiving import flow


ORIGIN = "https://test.example"


def test_receiving_route_requires_review_and_physical_possession(flow, preview_workflow_headers):
    _, _, _, inventory_id, sheet, receiver = flow
    app = create_app(catalog=None, receiving=receiver)
    app.secret_key = "synthetic-test-secret"
    client = app.test_client()
    headers = preview_workflow_headers(client, "receiving", ORIGIN)
    before = sheet.get_all_values()
    payload = {"scope": "isolated_test", "inventory_id": inventory_id}
    review = client.post("/api/receiving/review", base_url=ORIGIN,
                         json=payload, headers=headers)
    assert review.status_code == 200 and review.json["inventory_id"] == inventory_id
    request_id = uuid4().hex
    confirmation = {**payload, "request_id": request_id,
                    "review_token": review.json["review_token"],
                    "physical_possession": False}
    assert client.post("/api/receiving/confirm", base_url=ORIGIN,
                       json=confirmation, headers=headers).status_code == 409
    assert sheet.get_all_values() == before
    confirmation["physical_possession"] = True
    result = client.post("/api/receiving/confirm", base_url=ORIGIN,
                         json=confirmation, headers=headers)
    assert result.status_code == 201
    assert result.json["inventory_id"] == inventory_id
    assert result.json["status"] == "Inventory"
    assert sheet.get_all_values()[1][3] == "Inventory"
    lookup = client.get(f"/api/receiving/requests/{request_id}", base_url=ORIGIN,
                        headers={"X-Scan-Request": "1"})
    assert lookup.status_code == 200 and lookup.json == result.json
    assert client.post("/api/receiving/confirm", base_url=ORIGIN,
                       json=confirmation, headers=headers).json == result.json


def test_failed_copied_sheet_status_uses_separate_reviewed_retry(flow, preview_workflow_headers):
    _, _, _, inventory_id, sheet, receiver = flow
    app = create_app(catalog=None, receiving=receiver)
    app.secret_key = "synthetic-test-secret"
    client = app.test_client()
    headers = preview_workflow_headers(client, "receiving", ORIGIN)
    reviewed = client.post("/api/receiving/review", base_url=ORIGIN,
                           json={"scope": "isolated_test", "inventory_id": inventory_id},
                           headers=headers).json
    with sheet._lock:
        sheet._rows[1][9] = "999.00"
    result = client.post("/api/receiving/confirm", base_url=ORIGIN,
                         json={"scope": "isolated_test", "inventory_id": inventory_id,
                               "request_id": uuid4().hex, "review_token": reviewed["review_token"],
                               "physical_possession": True}, headers=headers)
    assert result.status_code == 201 and result.json["mirror_state"] == "needs_review"
    with sheet._lock:
        sheet._rows[1][9] = "0.13"
    retry = client.post("/api/receiving/sheet-retry/review", base_url=ORIGIN,
                        json={"scope": "isolated_test", "inventory_id": inventory_id},
                        headers=headers)
    assert retry.status_code == 200
    request_id = uuid4().hex
    body = {"scope": "isolated_test", "inventory_id": inventory_id,
            "request_id": request_id, "review_token": retry.json["review_token"]}
    done = client.post("/api/receiving/sheet-retry/confirm", base_url=ORIGIN,
                       json=body, headers=headers)
    assert done.status_code == 201 and done.json["mirror_state"] == "synced"
    assert sheet.get_all_values()[1][3] == "Inventory"
    lookup = client.get(f"/api/receiving/sheet-retry/requests/{request_id}",
                        base_url=ORIGIN, headers={"X-Scan-Request": "1"})
    assert lookup.status_code == 200 and lookup.json == done.json
