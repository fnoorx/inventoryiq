from copy import deepcopy
from decimal import Decimal

import pytest

from mobile_app.business_sheet_review import review_direct_sale

ID = "INV-000001"
HEADERS = ["Inventory ID", "Product Name", "Style Code", "Size", "Status", "Sale Date", "Platform", "Payout"]


def state():
    return dict(inventory_id=ID, inventory_snapshot=[dict(inventory_id=ID, product_name="Shoe",
        style_code="AA-001", size="9W", status="Sold", platform="Direct", sale_date="11/14/2026",
        payout=Decimal("100.25"), identity_hold=False)], tabs={"Sales": [HEADERS[:],
        [ID, "Shoe", "AA-001", "9W", "Pending", "", "", ""]],
        "Sales by Other": [["Style", "Size"]], "ITEMS ON HOLD": [["Style", "Size"]]},
        expected_old={"status": "Pending", "sale_date": "", "platform": "", "payout": ""})


def test_plan_has_exact_undo_and_binds_whole_snapshot():
    data = state()
    original = deepcopy(data)
    plan = review_direct_sale(**data)
    assert plan.changes == (("status", "Pending", "Sold"), ("sale_date", "", "11/14/2026"),
                            ("platform", "", "Direct"), ("payout", "", "100.25"))
    assert data == original
    data["tabs"]["ITEMS ON HOLD"].append(["other", "9"])
    assert review_direct_sale(**data).snapshot_digest != plan.snapshot_digest


@pytest.mark.parametrize("mutation", [
    lambda d: d["tabs"].pop("Sales by Other"),
    lambda d: d["tabs"]["Sales"].append(d["tabs"]["Sales"][1][:]),
    lambda d: d["tabs"]["Sales"].pop(),
    lambda d: d["tabs"]["Sales"][1].__setitem__(2, "AA001"),
    lambda d: d["tabs"]["Sales"][1].__setitem__(4, "Sold"),
    lambda d: d["inventory_snapshot"][0].__setitem__("payout", None),
    lambda d: d["inventory_snapshot"][0].__setitem__("payout", 100.25),
    lambda d: d["inventory_snapshot"][0].__setitem__("identity_hold", True),
    lambda d: d["expected_old"].pop("payout"),
])
def test_uncertain_evidence_is_rejected(mutation):
    data = state()
    mutation(data)
    with pytest.raises(ValueError):
        review_direct_sale(**data)
