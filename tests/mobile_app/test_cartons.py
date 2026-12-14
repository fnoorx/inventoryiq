"""Physical carton packing is isolated, ID-scoped and review-gated."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select

from mobile_app.cartons import IsolatedCartonPacking
from mobile_app.server import create_app
from mobile_app.shipments import IsolatedShipments
from services.database_schema import ensure_database_schema
from services.database_tables import activity_events, inventory_units, packing_cartons, packing_items
from services.inventory_repository import InventoryRepository, InventoryUnitInput


OWNER = "preview-owner"
ORIGIN = "https://test.example"


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "cartons.sqlite3"
    ensure_database_schema(path)
    repo = InventoryRepository(path)
    first, _ = repo.create_unit(InventoryUnitInput(
        location="TEST", purchase_date="11/15/2026", item_type="Footwear",
        style_code="ZZ0003-903", product_name="Test SampleX", size="9W",
        price_paid=Decimal("100.00"), total_cost=Decimal("113.00"), status="Inventory",
    ))
    second, _ = repo.create_unit(InventoryUnitInput(
        location="TEST", purchase_date="11/15/2026", item_type="Footwear",
        style_code="ZZ0003-903", product_name="Test SampleX", size="9W",
        price_paid=Decimal("100.00"), total_cost=Decimal("113.00"), status="Inventory",
    ))
    repo.engine.dispose()
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    packing = IsolatedCartonPacking(engine=engine, scope="isolated_test", test_database_path=path)
    yield engine, packing, first.inventory_id, second.inventory_id
    engine.dispose()


def new_carton(packing, label="A"):
    return packing.create(owner=OWNER, label=label, request_id=uuid4().hex)["carton_id"]


def confirm(packing, carton_id, inventory_id, request_id=None, review=None):
    review = review or packing.review_pack(owner=OWNER, carton_id=carton_id,
                                           inventory_id=inventory_id)
    return packing.confirm_pack(owner=OWNER, carton_id=carton_id,
                                inventory_id=inventory_id,
                                request_id=request_id or uuid4().hex,
                                review_token=review["review_token"],
                                physical_pair_confirmed=True, fit_confirmed=True)


@pytest.mark.parametrize("status", ["Pending", "Consigned", "On Hold", "Personal", "Sold", "Deleted"])
def test_direct_pack_refuses_non_inventory_status(setup, status):
    engine, packing, inventory_id, _ = setup
    carton = new_carton(packing)
    with engine.begin() as connection:
        connection.execute(inventory_units.update().where(inventory_units.c.inventory_id == inventory_id)
                           .values(status=status))
    with pytest.raises(ValueError, match="Inventory status"):
        packing.confirm_pack(owner=OWNER, carton_id=carton, inventory_id=inventory_id, request_id=uuid4().hex)
    assert packing.get(owner=OWNER, carton_id=carton)["items"] == []


def test_carton_shipment_is_exact_searchable_and_preserves_inventory(setup, tmp_path):
    engine, packing, first, second = setup
    carton = new_carton(packing, "Hallway")
    confirm(packing, carton, first)
    original = packing.get(owner=OWNER, carton_id=carton)["confirmation"]
    packing.rename(owner=OWNER, carton_id=carton, label="Blue box", expected_label="Hallway")
    confirm(packing, carton, second)
    for action in (packing.ship, packing.delete_carton):
        with pytest.raises(ValueError, match="carton changed"):
            action(owner=OWNER, carton_id=carton, confirmation=original)
    current = packing.get(owner=OWNER, carton_id=carton)
    saved = packing.ship(owner=OWNER, carton_id=carton, confirmation=current["confirmation"])
    assert packing.ship(owner=OWNER, carton_id=carton, confirmation=current["confirmation"]) == saved
    assert packing.list(owner=OWNER)["cartons"] == []
    with pytest.raises(ValueError, match="unshipped"):
        packing.remove_pair(owner=OWNER, carton_id=carton,
                            assignment_id=current["items"][0]["assignment_id"], edit=True)
    shipments = IsolatedShipments(engine=engine, scope="isolated_test",
                                 test_database_path=tmp_path / "cartons.sqlite3")
    for query in ("samplex 9w", "blue box", second, saved["shipment_id"]):
        [found] = shipments.search(owner=OWNER, query=query, offset=0)["shipments"]
        assert found["shipment_id"] == saved["shipment_id"]
        assert sorted(item["inventory_id"] for item in found["items"]) == [first, second]
    assert shipments.search(owner="other-owner", query="", offset=0)["shipments"] == []
    with engine.connect() as connection:
        assert connection.execute(select(inventory_units.c.status)).scalars().all() == ["Inventory", "Inventory"]


def test_confirmed_delete_releases_pairs_and_keeps_assignment_history(setup):
    engine, packing, first, _ = setup
    carton = new_carton(packing)
    confirm(packing, carton, first)
    confirmation = packing.get(owner=OWNER, carton_id=carton)["confirmation"]
    assert packing.delete_carton(owner=OWNER, carton_id=carton, confirmation=confirmation)["state"] == "deleted"
    with engine.connect() as connection:
        assert connection.scalar(select(packing_items.c.state)) == "removed"
    confirm(packing, new_carton(packing, "Other"), first)


def test_available_pairs_paginates_newest_first_and_excludes_unavailable_pairs(setup):
    engine, packing, first, second = setup
    carton = new_carton(packing)
    confirm(packing, carton, first)
    with engine.begin() as connection:
        unit = inventory_units
        template = dict(connection.execute(select(unit).where(unit.c.inventory_id == second)).mappings().one())
        connection.execute(unit.update().where(unit.c.inventory_id == second).values(status="Pending"))
        connection.execute(unit.insert(), [
            {**template, "inventory_id": f"INV-{index:06d}", "product_name": "Test Runner",
             "purchase_date": "2026-11-19"}
            for index in range(3, 36)
        ])
        connection.execute(unit.update().where(unit.c.inventory_id == "INV-000033").values(
            purchase_date="11/20/2026"))
        connection.execute(unit.update().where(unit.c.inventory_id == "INV-000034").values(
            identity_hold="Test identity hold"))
        connection.execute(unit.insert().values(**{
            **template, "inventory_id": "INV-000036", "purchase_date": "Unknown",
        }))
    page = packing.available_pairs(owner=OWNER, carton_id=carton)
    assert len(page["pairs"]) == 32
    assert [pair["inventory_id"] for pair in page["pairs"][:2]] == ["INV-000033", "INV-000035"]
    # The cursor stays usable after its pair is packed and disappears from the results.
    confirm(packing, carton, page["next_after"])
    page = packing.available_pairs(owner=OWNER, carton_id=carton, after=page["next_after"])
    assert [pair["inventory_id"] for pair in page["pairs"]] == ["INV-000036"]
    assert page["next_after"] is None
    assert packing.available_pairs(owner=OWNER, carton_id=carton, query="samplex")["pairs"] == page["pairs"]
    assert packing.available_pairs(owner=OWNER, carton_id=carton, query="%")["pairs"] == []
    with pytest.raises(KeyError):
        packing.available_pairs(owner="other-owner", carton_id=carton)


def test_direct_pack_remove_seal_and_delete_are_exact_and_durable(setup):
    engine, packing, first, second = setup
    carton, other = new_carton(packing), new_carton(packing)
    first_pack = packing.confirm_pack(owner=OWNER, carton_id=carton, inventory_id=first, request_id=uuid4().hex)
    with pytest.raises(ValueError, match="empty"):
        packing.delete_carton(owner=OWNER, carton_id=carton)
    with pytest.raises(KeyError):
        packing.remove_pair(owner=OWNER, carton_id=other, assignment_id=first_pack["assignment_id"])
    for _ in range(2):
        assert packing.remove_pair(owner=OWNER, carton_id=carton, assignment_id=first_pack["assignment_id"])["state"] == "removed"
    for _ in range(2):
        assert packing.delete_carton(owner=OWNER, carton_id=carton)["state"] == "deleted"
    assert [row["carton_id"] for row in packing.list(owner=OWNER)["cartons"]] == [other]
    assert packing.get(owner=OWNER, carton_id=other)["items"] == []
    repacked = packing.confirm_pack(owner=OWNER, carton_id=other, inventory_id=first, request_id=uuid4().hex)
    assert repacked["assignment_id"] != first_pack["assignment_id"]
    request_id = uuid4().hex
    with pytest.raises(ValueError, match="contents changed"):
        packing.confirm_seal(owner=OWNER, carton_id=other, request_id=request_id, expected_inventory_ids=[second])
    assert packing.confirm_seal(owner=OWNER, carton_id=other, request_id=request_id, expected_inventory_ids=[first])["created"]
    assert not packing.confirm_seal(owner=OWNER, carton_id=other, request_id=request_id, expected_inventory_ids=[first])["created"]
    with pytest.raises(ValueError, match="open carton"):
        packing.remove_pair(owner=OWNER, carton_id=other, assignment_id=repacked["assignment_id"])
    with engine.connect() as connection:
        assert connection.scalar(select(inventory_units.c.status).where(inventory_units.c.inventory_id == first)) == "Inventory"
        assert len(connection.execute(select(activity_events).where(activity_events.c.kind == "carton.remove")).all()) == 1
        assert len(connection.execute(select(activity_events).where(activity_events.c.kind == "carton.delete")).all()) == 1


def test_pack_needs_physical_confirmation_and_changes_no_inventory_row(setup):
    engine, packing, inventory_id, _ = setup
    with engine.connect() as connection:
        before = dict(connection.execute(select(inventory_units).where(
            inventory_units.c.inventory_id == inventory_id)).mappings().one())
    create_id = uuid4().hex
    carton = packing.create(owner=OWNER, label="Shelf A", request_id=create_id)
    assert packing.create(owner=OWNER, label="Shelf A", request_id=create_id) == carton
    with pytest.raises(ValueError, match="another carton"):
        packing.create(owner=OWNER, label="Shelf B", request_id=create_id)
    review = packing.review_pack(owner=OWNER, carton_id=carton["carton_id"],
                                 inventory_id=inventory_id)
    with pytest.raises(ValueError, match="physical pair"):
        packing.confirm_pack(owner=OWNER, carton_id=carton["carton_id"],
                             inventory_id=inventory_id, request_id=uuid4().hex,
                             review_token=review["review_token"],
                             physical_pair_confirmed=True, fit_confirmed=False)
    packed = confirm(packing, carton["carton_id"], inventory_id, review=review)
    assert packed["inventory_id"] == inventory_id
    assert packing.get(owner=OWNER, carton_id=carton["carton_id"])["items"][0]["inventory_id"] == inventory_id
    with engine.connect() as connection:
        after = dict(connection.execute(select(inventory_units).where(
            inventory_units.c.inventory_id == inventory_id)).mappings().one())
        events = connection.execute(select(activity_events)).mappings().all()
    assert after == before
    assert len(events) == 2
    assert {event["kind"] for event in events} == {"carton.create", "carton.pack"}


def test_same_unit_cannot_be_packed_into_two_cartons_and_retry_is_stable(setup):
    engine, packing, inventory_id, _ = setup
    first, second = new_carton(packing), new_carton(packing)
    request_id = uuid4().hex
    review = packing.review_pack(owner=OWNER, carton_id=first, inventory_id=inventory_id)
    saved = confirm(packing, first, inventory_id, request_id, review)
    assert confirm(packing, first, inventory_id, request_id, review) == saved
    with pytest.raises(ValueError, match="another pack action"):
        confirm(packing, second, inventory_id, request_id, review)
    with pytest.raises(ValueError, match="already packed"):
        packing.review_pack(owner=OWNER, carton_id=second, inventory_id=inventory_id)
    with engine.connect() as connection:
        assert len(connection.execute(select(packing_items)).all()) == 1
        assert len(connection.execute(select(packing_cartons)).all()) == 2


def test_stale_review_and_identity_hold_stop_before_pack(setup):
    engine, packing, inventory_id, other_id = setup
    carton = new_carton(packing)
    review = packing.review_pack(owner=OWNER, carton_id=carton, inventory_id=inventory_id)
    with engine.begin() as connection:
        connection.execute(inventory_units.update().where(
            inventory_units.c.inventory_id == inventory_id).values(product_name="Corrected test pair"))
        connection.execute(inventory_units.update().where(
            inventory_units.c.inventory_id == other_id).values(identity_hold="Synthetic hold"))
    with pytest.raises(ValueError, match="changed"):
        confirm(packing, carton, inventory_id, review=review)
    with pytest.raises(ValueError, match="identity hold"):
        packing.review_pack(owner=OWNER, carton_id=carton, inventory_id=other_id)
    assert packing.get(owner=OWNER, carton_id=carton)["items"] == []


def test_exact_ids_restart_and_concurrent_duplicate_stop(setup):
    engine, packing, inventory_id, _ = setup
    carton = new_carton(packing)
    with pytest.raises(ValueError, match="exact permanent"):
        packing.review_pack(owner=OWNER, carton_id=carton, inventory_id=inventory_id.lower())
    review = packing.review_pack(owner=OWNER, carton_id=carton, inventory_id=inventory_id)
    restarted = IsolatedCartonPacking(engine=engine, scope="isolated_test",
                                      test_database_path=engine.url.database)
    with pytest.raises(ValueError, match="Review this pair again"):
        confirm(restarted, carton, inventory_id, review=review)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(confirm, packing, carton, inventory_id, uuid4().hex, review)
                   for _ in range(2)]
        outcomes = []
        for future in futures:
            try:
                outcomes.append(future.result())
            except ValueError:
                outcomes.append("rejected")
    assert sum(isinstance(value, dict) for value in outcomes) == 1
    assert outcomes.count("rejected") == 1


def test_seal_reviews_exact_contents_and_is_durable_idempotent(setup):
    engine, packing, first, second = setup
    carton = new_carton(packing)
    with pytest.raises(ValueError, match="at least one"):
        packing.review_seal(owner=OWNER, carton_id=carton)
    confirm(packing, carton, first)
    confirm(packing, carton, second)
    with engine.connect() as connection:
        before_units = [dict(row) for row in connection.execute(
            select(inventory_units).order_by(inventory_units.c.inventory_id)).mappings()]
    review = packing.review_seal(owner=OWNER, carton_id=carton)
    assert [item["inventory_id"] for item in review["items"]] == [first, second]
    assert review["state"] == "open"
    request_id = uuid4().hex
    with pytest.raises(ValueError, match="physical pair"):
        packing.confirm_seal(owner=OWNER, carton_id=carton, request_id=request_id,
                             review_token=review["review_token"],
                             physical_contents_confirmed=True, fit_confirmed=False)
    sealed = packing.confirm_seal(owner=OWNER, carton_id=carton, request_id=request_id,
                                  review_token=review["review_token"],
                                  physical_contents_confirmed=True, fit_confirmed=True)
    assert sealed["state"] == "sealed" and sealed["inventory_ids"] == [first, second]
    assert sealed["created"] is True
    assert packing.get(owner=OWNER, carton_id=carton)["carton"]["state"] == "sealed"
    with pytest.raises(ValueError, match="not open"):
        packing.review_pack(owner=OWNER, carton_id=carton, inventory_id=first)
    with engine.begin() as connection:
        connection.execute(inventory_units.update().where(
            inventory_units.c.inventory_id == first).values(status="Sold"))
    repeated = packing.confirm_seal(owner=OWNER, carton_id=carton, request_id=request_id,
                                    review_token="expired-review-no-longer-needed",
                                    physical_contents_confirmed=True, fit_confirmed=True)
    assert repeated == {**sealed, "created": False}
    with engine.connect() as connection:
        after_units = [dict(row) for row in connection.execute(
            select(inventory_units).order_by(inventory_units.c.inventory_id)).mappings()]
        seal_events = connection.execute(select(activity_events).where(
            activity_events.c.kind == "carton.seal")).mappings().all()
    assert after_units[1] == before_units[1]
    assert after_units[0]["status"] == "Sold"
    assert len(seal_events) == 1
    assert first in seal_events[0]["detail"] and second in seal_events[0]["detail"]


def test_seal_stale_contents_restart_and_reused_request_block(setup):
    engine, packing, first, second = setup
    carton = new_carton(packing)
    confirm(packing, carton, first)
    stale = packing.review_seal(owner=OWNER, carton_id=carton)
    confirm(packing, carton, second)
    with pytest.raises(ValueError, match="changed"):
        packing.confirm_seal(owner=OWNER, carton_id=carton, request_id=uuid4().hex,
                             review_token=stale["review_token"],
                             physical_contents_confirmed=True, fit_confirmed=True)
    current = packing.review_seal(owner=OWNER, carton_id=carton)
    restarted = IsolatedCartonPacking(engine=engine, scope="isolated_test",
                                      test_database_path=engine.url.database)
    with pytest.raises(ValueError, match="Review this carton again"):
        restarted.confirm_seal(owner=OWNER, carton_id=carton, request_id=uuid4().hex,
                               review_token=current["review_token"],
                               physical_contents_confirmed=True, fit_confirmed=True)
    request_id = uuid4().hex
    packing.confirm_seal(owner=OWNER, carton_id=carton, request_id=request_id,
                         review_token=current["review_token"],
                         physical_contents_confirmed=True, fit_confirmed=True)
    other_carton = new_carton(packing)
    with pytest.raises(ValueError, match="another or changed"):
        packing.confirm_seal(owner=OWNER, carton_id=other_carton, request_id=request_id,
                             review_token=current["review_token"],
                             physical_contents_confirmed=True, fit_confirmed=True)


def test_seal_review_rejects_changed_pair_details_before_confirmation(setup):
    engine, packing, inventory_id, _ = setup
    carton = new_carton(packing)
    confirm(packing, carton, inventory_id)
    review = packing.review_seal(owner=OWNER, carton_id=carton)
    with engine.begin() as connection:
        connection.execute(inventory_units.update().where(
            inventory_units.c.inventory_id == inventory_id).values(size="10W"))
    with pytest.raises(ValueError, match="changed"):
        packing.confirm_seal(owner=OWNER, carton_id=carton, request_id=uuid4().hex,
                             review_token=review["review_token"],
                             physical_contents_confirmed=True, fit_confirmed=True)
    assert packing.get(owner=OWNER, carton_id=carton)["carton"]["state"] == "open"


def test_carton_routes_review_pack_and_seal_exact_contents(setup, preview_workflow_headers):
    _, packing, inventory_id, _ = setup
    app = create_app(catalog=None, carton_packing=packing)
    app.secret_key = "synthetic-test-secret"
    client = app.test_client()
    headers = preview_workflow_headers(client, "cartons", ORIGIN)
    carton = client.post("/api/cartons", base_url=ORIGIN, json={
        "scope": "isolated_test", "label": "A", "request_id": uuid4().hex,
    }, headers=headers)
    assert carton.status_code == 201
    carton_id = carton.get_json()["carton_id"]
    review = client.post(f"/api/cartons/{carton_id}/review", base_url=ORIGIN,
                         json={"scope": "isolated_test", "inventory_id": inventory_id},
                         headers=headers)
    assert review.status_code == 200
    reviewed = review.get_json()
    packed = client.post(f"/api/cartons/{carton_id}/pack", base_url=ORIGIN,
                         json={"scope": "isolated_test", "inventory_id": inventory_id,
                               "request_id": uuid4().hex, "review_token": reviewed["review_token"],
                               "physical_pair_confirmed": True, "fit_confirmed": True},
                         headers=headers)
    assert packed.status_code == 201
    available = client.get(f"/api/cartons/{carton_id}/available-pairs", base_url=ORIGIN, headers=headers)
    assert available.status_code == 200
    assert [pair["inventory_id"] for pair in available.json["pairs"]] == [setup[3]]
    assert client.get(f"/api/cartons/{carton_id}", base_url=ORIGIN,
                      headers={"X-Scan-Request": "1"}).get_json()["items"][0]["inventory_id"] == inventory_id
    assert client.post(f"/api/cartons/{carton_id}/seal/review", base_url=ORIGIN,
                       json={"scope": "isolated_test"},
                       headers={"X-Scan-Request": "1", "Origin": ORIGIN}).status_code == 403
    seal_review = client.post(f"/api/cartons/{carton_id}/seal/review", base_url=ORIGIN,
                              json={"scope": "isolated_test"}, headers=headers)
    assert seal_review.status_code == 200
    assert [item["inventory_id"] for item in seal_review.json["items"]] == [inventory_id]
    seal_body = {"scope": "isolated_test", "request_id": uuid4().hex,
                 "review_token": seal_review.json["review_token"],
                 "physical_contents_confirmed": True, "fit_confirmed": False}
    assert client.post(f"/api/cartons/{carton_id}/seal", base_url=ORIGIN,
                       json=seal_body, headers=headers).status_code == 409
    seal_body["fit_confirmed"] = True
    sealed = client.post(f"/api/cartons/{carton_id}/seal", base_url=ORIGIN,
                         json=seal_body, headers=headers)
    assert sealed.status_code == 201 and sealed.json["state"] == "sealed"
    assert client.post(f"/api/cartons/{carton_id}/seal", base_url=ORIGIN,
                       json=seal_body, headers=headers).status_code == 200
    assert client.get(f"/api/cartons/{carton_id}", base_url=ORIGIN,
                      headers={"X-Scan-Request": "1"}).json["carton"]["state"] == "sealed"
