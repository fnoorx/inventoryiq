import time

import pytest
from flask import Flask, session

from mobile_app.server import create_app
from mobile_app.shipment_routes import register_shipments
from mobile_app.shipments import IsolatedShipments
from mobile_app.cartons import IsolatedCartonPacking
from mobile_app.direct_sales import IsolatedDirectSales
from mobile_app.isolated_receiving import IsolatedReceiving
from mobile_app.inventory_edits import IsolatedInventoryEdits
from mobile_app.inventory_lifecycle import IsolatedInventoryLifecycle
from mobile_app.carton_routes import register_cartons
from mobile_app.direct_sale_routes import register_direct_sales, SALE_KEYS
from mobile_app.receiving_routes import register_receiving
from mobile_app.inventory_edit_routes import register_inventory_edits
from mobile_app.inventory_lifecycle_routes import register_inventory_lifecycle
from mobile_app.rehearsal_route_access import workflow_access, workflow_body, workflow_config


ORIGIN = "https://rehearsal.example"
SCAN_HEADERS = {"X-Scan-Request": "1"}
REHEARSAL = "business_rehearsal"
ISOLATED = "isolated_test"
CSRF_KEY = "workflow_csrf"


class RehearsalShipment(IsolatedShipments):
    scope = "business_rehearsal"

    def __init__(self):
        pass


@pytest.fixture
def app():
    app = Flask(__name__)
    app.secret_key = "test-key"
    app.extensions["business_auth_origin"] = ORIGIN
    return app


def test_rehearsal_requires_explicit_server_opt_in():
    with pytest.raises(ValueError):
        create_app(inventory_mode="business_readonly", shipments=RehearsalShipment())
    with pytest.raises(ValueError):
        create_app(inventory_mode="local_test", business_rehearsal_workflows=True)
    for scope in ("business_rehearsal", "business"):
        shared_controller = RehearsalShipment()
        shared_controller.scope = scope
        with pytest.raises(ValueError, match="guarded for this app's scope"):
            create_app(inventory_mode="local_test", shipments=shared_controller)
    unguarded = IsolatedShipments.__new__(IsolatedShipments)
    unguarded.scope = "isolated_test"
    with pytest.raises(ValueError):
        create_app(inventory_mode="business_readonly", shipments=unguarded,
                   business_rehearsal_workflows=True)
    production = create_app(inventory_mode="business_readonly")
    rehearsal = create_app(inventory_mode="business_readonly", shipments=RehearsalShipment(),
                           business_rehearsal_workflows=True)
    for path in ("/receiving", "/direct-sales", "/cartons", "/shipments"):
        assert production.test_client().get(path).status_code == 404
        assert rehearsal.test_client().get(path).status_code == 200


def test_stock_capability_is_only_exposed_in_rehearsal():
    class Browser:
        def browse(self, **kwargs):
            return {"units": [], "statuses": [], "total": 0, "matched": 0, "next_after": None}
    production = create_app(inventory_mode="business_readonly", inventory_browser=Browser())
    rehearsal = create_app(inventory_mode="business_readonly", inventory_browser=Browser(),
                           shipments=RehearsalShipment(), business_rehearsal_workflows=True)
    assert "rehearsal_workflows" not in production.test_client().get("/api/stock").get_json()
    assert rehearsal.test_client().get("/api/stock").get_json()["rehearsal_workflows"] is True


def test_shared_access_requires_a_current_session_and_https(app):
    now = time.time()
    expired_business = {"business_user": "owner-id", "business_until": now - 1}
    valid_business = {"business_user": "owner-id", "business_until": now + 60}
    accounts = (
        (ISOLATED, {"authenticated_at": now - 43_201}, {"authenticated_at": now - 1}),
        (REHEARSAL, expired_business, valid_business),
        ("business", expired_business, valid_business),
    )
    for scope, expired, valid in accounts:
        with app.test_request_context(base_url=ORIGIN, headers=SCAN_HEADERS):
            assert workflow_access(app, scope, CSRF_KEY)[1] == 401
            session.update(expired)
            assert workflow_access(app, scope, CSRF_KEY)[1] == 401
            session.update(valid)
            assert workflow_access(app, scope, CSRF_KEY) is None
        with app.test_request_context(base_url="http://rehearsal.example", headers=SCAN_HEADERS):
            session.update(valid)
            assert workflow_access(app, scope, CSRF_KEY)[1] == 403


def test_shared_write_guard_requires_same_origin_and_csrf(app):
    headers = {**SCAN_HEADERS, "Origin": ORIGIN, "X-CSRF-Token": "review-token"}
    invalid = (
        {"Origin": "https://foreign.example"}, {"Origin": ""},
        {"Sec-Fetch-Site": "cross-site"}, {"X-Scan-Request": ""},
        {"X-CSRF-Token": ""}, {"X-CSRF-Token": "wrong"},
    )
    for override, expected in [(case, 403) for case in invalid] + [({}, None)]:
        with app.test_request_context(base_url=ORIGIN, headers=headers | override, method="POST"):
            session.update(business_user="owner-id", business_until=time.time() + 60)
            session[CSRF_KEY] = "review-token"
            rejected = workflow_access(app, REHEARSAL, CSRF_KEY, writing=True)
            assert (rejected[1] if rejected else None) == expected, override


def test_shared_configuration_reuses_the_enabled_workflow_token(app):
    with app.test_request_context(base_url=ORIGIN, headers=SCAN_HEADERS):
        session["authenticated_at"] = time.time()
        assert workflow_config(app, ISOLATED, CSRF_KEY, enabled=False).json == {"enabled": False}
        assert CSRF_KEY not in session
        enabled = workflow_config(app, ISOLATED, CSRF_KEY, enabled=True).json
        assert enabled == {"enabled": True, "scope": ISOLATED, "csrf_token": session[CSRF_KEY]}
        assert workflow_config(app, ISOLATED, CSRF_KEY, enabled=True).json == enabled
    with app.test_request_context("/?unexpected=1", base_url=ORIGIN, headers=SCAN_HEADERS):
        session["authenticated_at"] = time.time()
        assert workflow_config(app, ISOLATED, CSRF_KEY, enabled=True)[1] == 400


def test_shared_body_checks_transport_scope_and_allowed_fields(app):
    body = {"scope": ISOLATED, "inventory_id": "INV-000001"}
    alternate = {"scope": ISOLATED, "assignment_id": "A"}
    shapes = {"optional": {"proof"}, "alternate": set(alternate)}
    for value in (body, body | {"proof": "signed"}, alternate):
        with app.test_request_context(method="POST", json=value):
            assert workflow_body(ISOLATED, set(body), 160, **shapes) == value
    invalid_requests = (
        {"json": body | {"scope": REHEARSAL}},
        {"json": body | {"extra": True}},
        {"json": alternate | {"proof": "signed"}},
        {"json": {"scope": ISOLATED}},
        {"json": []},
        {"data": "{", "content_type": "application/json"},
        {"data": "not JSON"},
        {"json": body | {"proof": "x" * 161}},
        {"json": body, "query_string": {"unexpected": "1"}},
    )
    for options in invalid_requests:
        with app.test_request_context(method="POST", **options):
            assert workflow_body(ISOLATED, set(body), 160, **shapes) is None, options


@pytest.mark.parametrize("feature,cls,register,path,review_path,method,payload", [
    ("inventory_edits", IsolatedInventoryEdits, register_inventory_edits, "inventory-edits", "review",
     "review", {"inventory_id": "INV-000001", "changes": {}}),
    ("inventory_lifecycle", IsolatedInventoryLifecycle, register_inventory_lifecycle, "inventory-lifecycle", "review",
     "review", {"inventory_id": "INV-000001", "operation": "delete"}),
    ("receiving", IsolatedReceiving, register_receiving, "receiving", "review", "review", {"inventory_id": "INV-000001"}),
    ("carton_packing", IsolatedCartonPacking, register_cartons, "cartons", "c1/review",
     "review_pack", {"inventory_id": "INV-000001"}),
    ("direct_sales", IsolatedDirectSales, register_direct_sales, "direct-sales", "review",
     "review", {"sale": dict.fromkeys(SALE_KEYS)}),
    ("shipments", IsolatedShipments, register_shipments, "shipments", "review", "review",
     {"shipment": dict.fromkeys(("inventory_id", "sale_id", "carton_id", "state", "carrier", "service", "tracking"))}),
])
def test_each_review_route_applies_the_scope_and_write_guard(app, feature, cls, register, path, review_path, method, payload):
    controller = cls.__new__(cls)
    controller.scope = ISOLATED
    with pytest.raises(ValueError, match="isolated test"):
        create_app(inventory_mode="business_readonly", **{feature: controller})

    controller.scope = REHEARSAL
    calls = []
    setattr(controller, method, lambda **kwargs: calls.append(kwargs) or {"scope": ISOLATED})
    register(app, controller=controller, scope=REHEARSAL)
    client = app.test_client()
    config_url = f"/api/{path}/config"
    assert client.get(config_url, base_url=ORIGIN, headers=SCAN_HEADERS).status_code == 401
    with client.session_transaction(base_url=ORIGIN) as signed_in:
        signed_in.update(business_user="owner-id", business_until=time.time() + 60)
    config = client.get(config_url, base_url=ORIGIN, headers=SCAN_HEADERS).json
    assert config["scope"] == REHEARSAL
    body = {"scope": REHEARSAL, **payload}
    endpoint = f"/api/{path}/{review_path}"
    headers = {**SCAN_HEADERS, "Origin": ORIGIN}
    assert client.post(endpoint, base_url=ORIGIN, json=body, headers=headers).status_code == 403
    headers["X-CSRF-Token"] = config["csrf_token"]
    assert client.post(endpoint, base_url=ORIGIN, json=body | {"scope": "business"}, headers=headers).status_code == 400
    response = client.post(endpoint, base_url=ORIGIN, json=body, headers=headers)
    assert response.status_code == 200 and response.json["scope"] == REHEARSAL
    assert len(calls) == 1 and calls[0]["owner"] == "owner-id"
