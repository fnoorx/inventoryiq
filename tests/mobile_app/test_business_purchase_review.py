from copy import deepcopy
from uuid import uuid4

import pytest

from mobile_app.business_purchase_review import review_purchase_evidence


def evidence():
    return {"purchase": {"request_id": str(uuid4()), "product_name": "Synthetic", "style_code": "AA-01",
        "size": "9W", "item_type": "Footwear", "retailer": "Test", "location": "Test",
        "purchase_date": "2026-11-14", "currency": "CAD", "quantity": 1,
        "price_paid": "100.25", "total_cost": "113.28"}, "inventory_snapshot": [],
        "tabs": {"Sales": [["Inventory ID"]], "Sales by Other": [["Style", "Size"], ["AA-01", "9W"]],
                 "ITEMS ON HOLD": [["Style"], [""], ["unrelated"]]}}


def test_idless_history_is_always_unresolved_and_no_write_is_enabled():
    data = evidence()
    before = deepcopy(data)
    result = review_purchase_evidence(**data)
    assert result.idless_rows_to_review == (("Sales by Other", (2,)), ("ITEMS ON HOLD", (3,)))
    assert not result.write_enabled
    assert data == before
    data["tabs"]["ITEMS ON HOLD"][2][0] = "changed"
    assert review_purchase_evidence(**data).digest != result.digest


def test_empty_idless_history_still_never_enables_writes():
    data = evidence()
    data["tabs"]["Sales by Other"] = [["Style"]]
    data["tabs"]["ITEMS ON HOLD"] = [["Style"]]
    assert review_purchase_evidence(**data).write_enabled is False


def test_missing_snapshot_and_missing_amount_fail_closed():
    data = evidence()
    data["tabs"].pop("ITEMS ON HOLD")
    with pytest.raises(ValueError):
        review_purchase_evidence(**data)
    data = evidence()
    del data["purchase"]["total_cost"]
    with pytest.raises(ValueError):
        review_purchase_evidence(**data)
