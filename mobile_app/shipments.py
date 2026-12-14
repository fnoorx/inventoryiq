"""Shipment recording; no carrier, label or Sheet operations."""
from dataclasses import asdict
import json
import secrets
from uuid import uuid4

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import literal, or_, select, union_all

from mobile_app.cartons import _fingerprint, _now, _owner, _request_id
from mobile_app.shipping_preview import (HEX_ID, ShippingRequest, UnitSnapshot, SaleLink,
    CartonSnapshot, PackingLink, ShipmentClaim, preview_shipping)
from services.activity_events import record_activity
from mobile_app.workflow_storage import begin_workflow_write, validate_workflow_storage
from services.database_tables import (inventory_units, app_sales, app_sale_items,
    packing_cartons, packing_items, app_shipments, activity_events, carton_shipments)

SHIPMENT_LINKS = ("inventory_id", "sale_id", "carton_id")
SHIPMENT_FIELDS = ("state", "carrier", "service", "tracking")
PRODUCT_FIELDS = ("inventory_id", "product_name", "style_code", "size")


class IsolatedShipments:
    def __init__(self, *, engine, scope, test_database_path):
        validate_workflow_storage(engine, scope, test_database_path)
        self.engine, self.scope = engine, scope
        self._signer = URLSafeTimedSerializer(secrets.token_bytes(32), salt="isolated-shipment")

    def search(self, *, owner, query, offset):
        owner = _owner(owner)
        cartons = select(
            carton_shipments.c.shipment_id, carton_shipments.c.carton_name,
            carton_shipments.c.shipped_at.label("date"), carton_shipments.c.contents,
            literal("handed_to_carrier").label("state"), literal(None).label("tracking"),
            *(literal(None).label(key) for key in (*PRODUCT_FIELDS, "sale_id", "carton_id", "carrier", "service")),
        ).where(carton_shipments.c.owner == owner)
        sales = select(
            app_shipments.c.shipment_id, packing_cartons.c.label, app_shipments.c.created_at,
            literal(None), app_shipments.c.state, app_shipments.c.tracking,
            *(inventory_units.c[key] for key in PRODUCT_FIELDS),
            app_shipments.c.sale_id, app_shipments.c.carton_id, app_shipments.c.carrier, app_shipments.c.service,
        ).join(packing_cartons, app_shipments.c.carton_id == packing_cartons.c.carton_id).join(
            inventory_units, app_shipments.c.inventory_id == inventory_units.c.inventory_id,
        ).where(app_shipments.c.owner == owner, packing_cartons.c.owner == owner)
        records = union_all(cartons, sales).subquery()
        fields = ("shipment_id", "sale_id", "carton_name", "contents", "tracking", "inventory_id",
                  "product_name", "style_code", "size")
        statement = select(records).where(*(
            or_(*(records.c[key].icontains(term, autoescape=True) for key in fields))
            for term in query.split()
        )).order_by(records.c.date.desc(), records.c.shipment_id.desc()).limit(51).offset(offset)
        with self.engine.connect() as connection:
            rows = connection.execute(statement).mappings().all()
        results = []
        for row in rows[:50]:
            items = json.loads(row["contents"]) if row["contents"] is not None else [
                {key: row[key] for key in PRODUCT_FIELDS}]
            result = {key: row[key] for key in ("shipment_id", "carton_name", "date", "state", "tracking")} | {"items": items}
            if row["sale_id"] is not None:
                result["sale_shipment"] = {key: row[key] for key in (*SHIPMENT_LINKS, *SHIPMENT_FIELDS)}
            results.append(result)
        return {"shipments": results, "next_offset": offset + 50 if len(rows) > 50 else None}

    def sale_context(self, *, owner, sale_id):
        """Find the exact owned sale and its recorded carton without assigning anything."""
        owner = _owner(owner)
        if not isinstance(sale_id, str) or HEX_ID.fullmatch(sale_id) is None:
            raise ValueError("Use an exact sale ID.")
        with self.engine.connect() as connection:
            sale = connection.execute(select(
                app_sales.c.state, app_sale_items.c.released_at, inventory_units.c.status,
                inventory_units.c.identity_hold, *(inventory_units.c[key] for key in PRODUCT_FIELDS),
            ).select_from(app_sales).join(app_sale_items).join(inventory_units).where(
                app_sales.c.sale_id == sale_id, app_sales.c.owner == owner,
            )).mappings().one_or_none()
            if sale is None:
                return None
            product = {key: sale[key] for key in PRODUCT_FIELDS}
            result = {"scope": self.scope, "sale_id": sale_id, "product": product, "carton": None,
                      "shipment_id": None, "blocked": None}
            if sale["state"] != "sold" or sale["released_at"] is not None or sale["status"].strip().casefold() != "sold":
                return result | {"blocked": "This sale is no longer active."}
            inventory_id = sale["inventory_id"]
            saved_id = connection.scalar(select(app_shipments.c.shipment_id).where(
                app_shipments.c.sale_id == sale_id, app_shipments.c.inventory_id == inventory_id,
                app_shipments.c.owner == owner, app_shipments.c.state != "failed",
            ))
            if saved_id is not None:
                return result | {"shipment_id": saved_id}
            if sale["identity_hold"]:
                return result | {"blocked": "Review the inventory identity before recording a shipment."}
            cartons = connection.execute(select(
                packing_cartons.c.carton_id, packing_cartons.c.label, packing_cartons.c.state,
            ).select_from(packing_items).join(packing_cartons).where(
                packing_items.c.inventory_id == inventory_id, packing_items.c.state == "packed",
                packing_items.c.owner == owner, packing_cartons.c.owner == owner,
            )).mappings().all()
            if len(cartons) != 1:
                return result | {"blocked": "This sale needs one sealed carton containing the sold pair."}
            carton = cartons[0]
            result["carton"] = {key: carton[key] for key in ("carton_id", "label")}
            if carton["state"] != "sealed":
                return result | {"blocked": "This sale needs a sealed, unshipped carton."}
            shipment = ShippingRequest(inventory_id, sale_id, carton["carton_id"], "ready")
            try:
                self._snapshot(connection, owner, shipment)
            except ValueError:
                return result | {"blocked": "Review the carton contents and any existing shipment before continuing."}
            return result

    def _snapshot(self, connection, owner, shipment, *, exclude_shipment_id=None):
        if not isinstance(shipment, ShippingRequest):
            raise ValueError("Review one shipment without buyer details.")
        # Validate the request before using it in queries.
        preview_shipping(shipment, units_by_id={}, sales_by_id={}, cartons_by_id={},
                         packing_by_unit={}, shipments_by_unit={})
        unit = connection.execute(select(inventory_units).where(
            inventory_units.c.inventory_id == shipment.inventory_id)).mappings().all()
        sales = connection.execute(select(app_sales, app_sale_items.c.inventory_id).join(
            app_sale_items, app_sale_items.c.sale_id == app_sales.c.sale_id).where(
            app_sales.c.sale_id == shipment.sale_id, app_sales.c.owner == owner,
            app_sale_items.c.released_at.is_(None))).mappings().all()
        cartons = connection.execute(select(packing_cartons).where(
            packing_cartons.c.carton_id == shipment.carton_id,
            packing_cartons.c.owner == owner)).mappings().all()
        packs = connection.execute(select(packing_items).where(
            packing_items.c.inventory_id == shipment.inventory_id)).mappings().all()
        contents = connection.execute(select(packing_items).where(
            packing_items.c.carton_id == shipment.carton_id,
            packing_items.c.state == "packed")).mappings().all()
        claims = connection.execute(select(app_shipments).where(
            app_shipments.c.inventory_id == shipment.inventory_id)).mappings().all()
        other_claims = [r for r in claims if r["shipment_id"] != exclude_shipment_id]
        preview = preview_shipping(shipment,
            units_by_id={shipment.inventory_id: [UnitSnapshot(r["inventory_id"], r["status"], r["identity_hold"]) for r in unit]},
            sales_by_id={shipment.sale_id: [SaleLink(r["sale_id"], r["inventory_id"], r["state"]) for r in sales]},
            cartons_by_id={shipment.carton_id: [CartonSnapshot(r["carton_id"], r["state"]) for r in cartons]},
            packing_by_unit={shipment.inventory_id: [PackingLink(r["carton_id"], r["inventory_id"], r["state"]) for r in packs]},
            shipments_by_unit={shipment.inventory_id: [ShipmentClaim(r["shipment_id"], r["sale_id"], r["carton_id"], r["inventory_id"], r["state"]) for r in other_claims]})
        if len(contents) != 1 or contents[0]["inventory_id"] != shipment.inventory_id or contents[0]["owner"] != owner:
            raise ValueError("This shipment requires a sealed carton containing only this unit.")
        if not preview.ready_for_recording:
            raise ValueError("Shipment needs review: " + ", ".join(preview.holds))
        fingerprint = _fingerprint({"request": asdict(shipment), "unit": [dict(r) for r in unit],
            "sales": [dict(r) for r in sales], "cartons": [dict(r) for r in cartons],
            "packs": [dict(r) for r in packs], "contents": [dict(r) for r in contents],
            "claims": [dict(r) for r in claims]})
        return preview, fingerprint

    def review(self, *, owner, shipment):
        owner = _owner(owner)
        with self.engine.connect() as connection:
            preview, fingerprint = self._snapshot(connection, owner, shipment)
        return {"scope": self.scope, "shipment": asdict(preview),
                "review_token": self._signer.dumps({"owner": owner, "fingerprint": fingerprint}),
                "expires_in_seconds": 600}

    def confirm(self, *, owner, shipment, request_id, review_token):
        owner, request_id = _owner(owner), _request_id(request_id)
        with self.engine.connect() as connection:
            begin_workflow_write(connection)
            try:
                prior = connection.execute(select(app_shipments).where(
                    app_shipments.c.request_id == request_id)).mappings().one_or_none()
                if prior:
                    request_fingerprint = "request:" + _fingerprint(asdict(shipment))
                    saved_fingerprint = prior["review_fingerprint"]
                    # Legacy records stored a snapshot hash, not an input hash.
                    # Only recover those while no update has ever been recorded.
                    legacy_match = False
                    if not saved_fingerprint.startswith("request:"):
                        updated = connection.execute(select(activity_events.c.event_key).where(
                            activity_events.c.kind == "shipment.update",
                            activity_events.c.detail.contains(f'"shipment_id": "{prior["shipment_id"]}"'),
                        ).limit(1)).first()
                        legacy_match = updated is None and all(
                            prior[k] == v for k, v in asdict(shipment).items())
                    if (prior["owner"] != owner or
                            (saved_fingerprint != request_fingerprint and not legacy_match)):
                        raise ValueError("This request ID belongs to another shipment.")
                    result = dict(prior)
                else:
                    try:
                        if not isinstance(review_token, str) or len(review_token) > 1200:
                            raise BadSignature("invalid")
                        reviewed = self._signer.loads(review_token, max_age=600)
                    except (BadSignature, SignatureExpired):
                        raise ValueError("Review this shipment again.") from None
                    _, fingerprint = self._snapshot(connection, owner, shipment)
                    if reviewed != {"owner": owner, "fingerprint": fingerprint}:
                        raise ValueError("Shipment or linked records changed. Review again.")
                    result = {"shipment_id": uuid4().hex, "request_id": request_id,
                        "owner": owner, **asdict(shipment), "review_fingerprint": "request:" + _fingerprint(asdict(shipment)),
                        "created_at": _now()}
                    connection.execute(app_shipments.insert().values(**result))
                    record_activity(connection, event_key=f"shipment:create:{request_id}",
                        kind="shipment.create", status="completed", severity="info",
                        title="Shipment recorded", summary=f"Shipment recorded for {shipment.inventory_id}.",
                        action_url="/shipments")
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return {"scope": self.scope, **{k: result[k] for k in
            ("shipment_id", "sale_id", "carton_id", "inventory_id", "state", "carrier", "service", "tracking", "created_at")}}

    def get_by_request_id(self, *, owner, request_id):
        owner, request_id = _owner(owner), _request_id(request_id)
        with self.engine.connect() as connection:
            row = connection.execute(select(app_shipments).where(app_shipments.c.owner == owner,
                app_shipments.c.request_id == request_id)).mappings().one_or_none()
        if row is None:
            return None
        return {"scope": self.scope, **{k: row[k] for k in
            ("shipment_id", "sale_id", "carton_id", "inventory_id", "state", "carrier", "service", "tracking", "created_at")}}


    def _update_snapshot(self, connection, owner, shipment_id, shipment):
        from mobile_app.cartons import _carton_id
        shipment_id = _carton_id(shipment_id)
        old = connection.execute(select(app_shipments).where(
            app_shipments.c.shipment_id == shipment_id, app_shipments.c.owner == owner)).mappings().one_or_none()
        if old is None:
            raise ValueError("Shipment not found.")
        if any(old[k] != getattr(shipment, k) for k in ("sale_id", "carton_id", "inventory_id")):
            raise ValueError("Shipment links cannot be changed.")
        allowed = {"ready": {"ready", "labelled", "handed_to_carrier"},
                   "labelled": {"labelled", "handed_to_carrier"},
                   "handed_to_carrier": {"handed_to_carrier"}}
        if shipment.state not in allowed.get(old["state"], set()):
            raise ValueError("Choose a valid shipment progress state; delivery is not inferred.")
        if all(old[k] == getattr(shipment, k) for k in ("state", "carrier", "service", "tracking")):
            raise ValueError("No shipment details changed.")
        _, fingerprint = self._snapshot(connection, owner, shipment, exclude_shipment_id=shipment_id)
        return old, _fingerprint({"shipment": dict(old), "links": fingerprint})

    def review_update(self, *, owner, shipment_id, shipment, field=None, expected_value=None):
        owner = _owner(owner)
        if field is not None and field not in SHIPMENT_FIELDS:
            raise ValueError("Choose one shipment detail.")
        with self.engine.connect() as connection:
            old, fingerprint = self._update_snapshot(connection, owner, shipment_id, shipment)
            if field is not None and (old[field] != expected_value or any(
                    old[key] != getattr(shipment, key) for key in SHIPMENT_FIELDS if key != field)):
                raise ValueError("Shipment details changed. Refresh before reviewing.")
        return {"scope": self.scope, "shipment_id": shipment_id,
                "old": {k: old[k] for k in ("state", "carrier", "service", "tracking")},
                "new": asdict(shipment), "review_token": self._signer.dumps(
                    {"owner": owner, "shipment_id": shipment_id, "fingerprint": fingerprint}),
                "expires_in_seconds": 600}

    def confirm_update(self, *, owner, shipment_id, shipment, request_id, review_token):
        import json
        owner, request_id = _owner(owner), _request_id(request_id)
        event_key = f"shipment:update:{request_id}"
        with self.engine.connect() as connection:
            begin_workflow_write(connection)
            try:
                prior = connection.execute(select(activity_events.c.detail).where(
                    activity_events.c.event_key == event_key)).scalar_one_or_none()
                if prior is not None:
                    result = json.loads(prior)
                    if (result.get("owner") != owner or result.get("shipment_id") != shipment_id
                            or result.get("new") != asdict(shipment)):
                        raise ValueError("This request ID belongs to another shipment update.")
                else:
                    try:
                        if not isinstance(review_token, str) or len(review_token) > 1200:
                            raise BadSignature("invalid")
                        reviewed = self._signer.loads(review_token, max_age=600)
                    except (BadSignature, SignatureExpired):
                        raise ValueError("Review the shipment update again.") from None
                    old, fingerprint = self._update_snapshot(connection, owner, shipment_id, shipment)
                    if reviewed != {"owner": owner, "shipment_id": shipment_id, "fingerprint": fingerprint}:
                        raise ValueError("Shipment or linked records changed. Review again.")
                    old_values = {k: old[k] for k in ("state", "carrier", "service", "tracking")}
                    new_values = {k: getattr(shipment, k) for k in old_values}
                    connection.execute(app_shipments.update().where(app_shipments.c.shipment_id == shipment_id).values(**new_values))
                    result = {"owner": owner, "shipment_id": shipment_id, "old": old_values, "new": asdict(shipment)}
                    record_activity(connection, event_key=event_key, kind="shipment.update",
                        status="completed", severity="info", title="Shipment updated",
                        summary=f"Shipment updated for {shipment.inventory_id}.",
                        detail=json.dumps(result, sort_keys=True), action_url="/shipments")
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return {"scope": self.scope, **result}

    def get_update_request(self, *, owner, request_id):
        import json
        owner, request_id = _owner(owner), _request_id(request_id)
        with self.engine.connect() as connection:
            detail = connection.execute(select(activity_events.c.detail).where(
                activity_events.c.event_key == f"shipment:update:{request_id}")).scalar_one_or_none()
        if detail is None:
            return None
        result = json.loads(detail)
        return {"scope": self.scope, **result} if result.get("owner") == owner else None
