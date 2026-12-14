import re
from datetime import date
from decimal import Decimal

import cv2
import numpy as np
import pytest

from mobile_app.preview_auth import protect_preview
from mobile_app.receipt_extraction import ReceiptLineProposal, ReceiptProposal
from mobile_app.server import create_app


BASE = "https://phone-lab.trycloudflare.com"
LOCAL = {"REMOTE_ADDR": "127.0.0.1"}
HEADERS = {"Origin": BASE, "X-Scan-Request": "1"}
PHOTO = cv2.imencode(".png", np.full((30, 40, 3), 255, np.uint8))[1].tobytes()


class FakeExtractor:
    def __init__(self):
        self.calls = []

    def extract(self, image, *, mime_type):
        self.calls.append((image, mime_type))
        return ReceiptProposal(
            retailer="S1", receipt_reference="R-1", purchase_date=date(2026, 11, 14),
            currency="CAD", subtotal=Decimal("100.00"), tax=None, shipping=None,
            discount=None, total=Decimal("113.00"),
            lines=(ReceiptLineProposal("Shoe", "ABC-123", "9W", 1, Decimal("100.00")),),
            warnings=(),
        )


def make_client(extractor=None):
    app = create_app(trust_preview_proxy=True, inventory=object(), receipt_extractor=extractor)
    protect_preview(app, "654321")
    return app.test_client()


def login(client):
    page = client.get("/preview-login", base_url=BASE, environ_overrides=LOCAL)
    token = re.search(rb'name="csrf_token" value="([^"]+)"', page.data)[1].decode()
    response = client.post("/preview-login", data={"password": "654321", "csrf_token": token},
                           base_url=BASE, environ_overrides=LOCAL, headers={"Origin": BASE})
    assert response.status_code == 303


def post(client, image=PHOTO, content_type="image/png", headers=HEADERS):
    return client.post("/api/receipt/propose", data=image, content_type=content_type,
                       base_url=BASE, environ_overrides=LOCAL, headers=headers)


def test_receipt_route_requires_protected_https_login_and_is_default_off():
    extractor = FakeExtractor()
    client = make_client(extractor)
    assert post(client).status_code == 401
    login(client)
    assert client.get("/api/receipt/config", base_url=BASE, environ_overrides=LOCAL,
                      headers={"X-Scan-Request": "1"}).json["available"] is True
    assert post(client, headers={"Origin": "https://other.invalid", "X-Scan-Request": "1"}).status_code == 403
    assert post(client, headers={"Origin": BASE, "X-Scan-Request": "1", "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert extractor.calls == []
    disabled = make_client()
    login(disabled)
    assert post(disabled).status_code == 503


def test_receipt_route_returns_only_review_proposal_without_inventory_write():
    extractor = FakeExtractor()
    client = make_client(extractor)
    login(client)
    response = post(client)
    assert response.status_code == 200
    proposal = response.json["proposal"]
    assert proposal["purchase_date"] == "2026-11-14"
    assert proposal["tax"] is None
    assert proposal["total"] == "113.00"
    assert proposal["lines"][0]["printed_line_total"] == "100.00"
    assert proposal["requires_review"] is True
    assert "final_cost" not in proposal["lines"][0]
    assert extractor.calls == [(PHOTO, "image/png")]
    assert response.headers["Cache-Control"] == "no-store"
    assert "image" not in proposal


@pytest.mark.parametrize("image,mime", [(b"not an image", "image/png"),
                                         (PHOTO, "image/jpeg"), (PHOTO, "image/gif")])
def test_invalid_photo_never_reaches_provider(image, mime):
    extractor = FakeExtractor()
    client = make_client(extractor)
    login(client)
    assert post(client, image=image, content_type=mime).status_code in {400, 415}
    assert extractor.calls == []


def test_business_mode_rejects_receipt_provider_injection():
    with pytest.raises(ValueError, match="isolated HTTPS preview"):
        create_app(inventory_mode="business_readonly", trust_preview_proxy=True,
                   receipt_extractor=FakeExtractor())
