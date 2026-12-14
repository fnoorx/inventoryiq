"""Isolated carton capture by permanent inventory ID; no external writes."""

from datetime import datetime, timezone
from hashlib import sha256
import json
import re
import secrets
from uuid import UUID, uuid4

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import and_, literal, or_, select

from services.activity_events import record_activity
from mobile_app.workflow_storage import begin_workflow_write, validate_workflow_storage
from mobile_app.stock import _purchase_sort_date, validate_inventory_id
from services.database_tables import (
    activity_events, app_sale_items, app_shipments, carton_shipments, inventory_units,
    packing_cartons, packing_items,
)


REVIEW_SECONDS = 600
INVENTORY_ID = re.compile(r"INV-(?:[0-9]{6}|[1-9][0-9]{6,})\Z")
HEX_ID = re.compile(r"[0-9a-f]{32}\Z")
_DIRECT = object()


def _owner(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 128
            or not all(char.isascii() and (char.isalnum() or char in "_-") for char in value)):
        raise ValueError("Use a signed-in owner.")
    return value


def _request_id(value):
    try:
        parsed = UUID(value)
    except (AttributeError, TypeError, ValueError):
        raise ValueError("Use a new request UUID.") from None
    if not isinstance(value, str) or parsed.version != 4 or parsed.hex != value:
        raise ValueError("Use a new request UUID.")
    return value


def _carton_id(value):
    if not isinstance(value, str) or HEX_ID.fullmatch(value) is None:
        raise ValueError("Use an exact carton ID.")
    return value


def _inventory_id(value):
    if (not isinstance(value, str) or INVENTORY_ID.fullmatch(value) is None
            or int(value[4:]) < 1):
        raise ValueError("Use an exact permanent inventory ID.")
    return value


def _label(value):
    if not isinstance(value, str) or len(value) > 80 or any(ord(char) < 32 for char in value):
        raise ValueError("Carton label must be at most 80 printable characters.")
    return value.strip()


def _fingerprint(row):
    encoded = json.dumps(dict(row), sort_keys=True, default=str, separators=(",", ":"))
    return sha256(encoded.encode("utf-8")).hexdigest()


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class IsolatedCartonPacking:
    """Existing separate test SQLite file only; construction never migrates."""

    def __init__(self, *, engine, scope, test_database_path):
        validate_workflow_storage(engine, scope, test_database_path)
        self.engine, self.scope = engine, scope
        self._signer = URLSafeTimedSerializer(secrets.token_bytes(32), salt="isolated-carton-pack")
        self._seal_signer = URLSafeTimedSerializer(secrets.token_bytes(32), salt="isolated-carton-seal")

    @staticmethod
    def _carton(connection, carton_id, owner, *, include_deleted=False):
        row = connection.execute(select(packing_cartons).where(
            packing_cartons.c.carton_id == carton_id,
            packing_cartons.c.owner == owner,
        )).mappings().one_or_none()
        if row is None or (row["state"] == "deleted" and not include_deleted):
            raise KeyError("Carton was not found.")
        return row

    @staticmethod
    def _unit(connection, inventory_id):
        row = connection.execute(select(inventory_units).where(
            inventory_units.c.inventory_id == inventory_id,
        )).mappings().one_or_none()
        if row is None:
            raise KeyError("Inventory ID was not found.")
        if row["identity_hold"]:
            raise ValueError("This unit has an identity hold and cannot be packed.")
        return row

    def _packable_unit(self, connection, inventory_id):
        unit = self._unit(connection, inventory_id)
        if unit["status"] != "Inventory":
            raise ValueError("Only pairs with Inventory status can be packed.")
        return unit

    @staticmethod
    def _active(connection, inventory_id):
        return connection.execute(select(packing_items).where(
            packing_items.c.inventory_id == inventory_id,
            packing_items.c.state == "packed",
        )).mappings().one_or_none()

    def create(self, *, owner, label, request_id):
        owner, label, request_id = _owner(owner), _label(label), _request_id(request_id)
        with self.engine.connect() as connection:
            begin_workflow_write(connection)
            try:
                prior = connection.execute(select(packing_cartons).where(
                    packing_cartons.c.create_request_id == request_id,
                )).mappings().one_or_none()
                if prior is not None:
                    if prior["owner"] != owner or prior["label"] != label:
                        raise ValueError("This request ID belongs to another carton.")
                    result = dict(prior)
                else:
                    result = {"carton_id": uuid4().hex, "create_request_id": request_id,
                              "owner": owner, "label": label, "state": "open",
                              "created_at": _now()}
                    connection.execute(packing_cartons.insert().values(**result))
                    record_activity(connection, event_key=f"carton:create:{request_id}",
                                    kind="carton.create", status="completed", severity="info",
                                    title="Carton created",
                                    summary=label or "Unnamed carton",
                                    action_url="/cartons")
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return {key: result[key] for key in ("carton_id", "label", "state", "created_at")}

    def list(self, *, owner):
        owner = _owner(owner)
        with self.engine.connect() as connection:
            rows = connection.execute(select(packing_cartons).where(
                packing_cartons.c.owner == owner,
                packing_cartons.c.state.in_(("open", "sealed")),
                ~select(app_shipments.c.shipment_id).where(
                    app_shipments.c.carton_id == packing_cartons.c.carton_id,
                    app_shipments.c.state.in_(("handed_to_carrier", "delivered")),
                ).exists(),
            ).order_by(packing_cartons.c.created_at.desc(),
                       packing_cartons.c.carton_id.desc()).limit(50)).mappings().all()
        return {"scope": self.scope, "cartons": [
            {key: row[key] for key in ("carton_id", "label", "state", "created_at")}
            for row in rows]}

    def get(self, *, owner, carton_id):
        owner, carton_id = _owner(owner), _carton_id(carton_id)
        with self.engine.connect() as connection:
            carton = self._carton(connection, carton_id, owner)
            rows = self._items(connection, carton_id)
        return {"scope": self.scope, "carton": {
            key: carton[key] for key in ("carton_id", "label", "state", "created_at")},
            "items": [{key: value for key, value in row.items() if key != "owner"} for row in rows],
            "confirmation": self._confirmation(carton, rows)}

    def available_pairs(self, *, owner, carton_id, query="", after=""):
        owner, carton_id = _owner(owner), _carton_id(carton_id)
        if len(query) > 200 or "\x00" in query:
            raise ValueError("Use a search of up to 200 characters.")
        if after:
            validate_inventory_id(after)
        unit = inventory_units.c
        fields = (unit.inventory_id, unit.product_name, unit.style_code, unit.size)
        filters = [
            unit.status == "Inventory",
            or_(unit.identity_hold.is_(None), unit.identity_hold == ""),
            ~select(packing_items.c.assignment_id).where(
                packing_items.c.inventory_id == unit.inventory_id, packing_items.c.state == "packed",
            ).exists(),
        ]
        if query.strip():
            filters.append(or_(*(field.icontains(query.strip(), autoescape=True) for field in fields)))
        sort_date = _purchase_sort_date(unit.purchase_date)
        page_size = 32
        with self.engine.connect() as connection:
            self._check_editable(connection, self._carton(connection, carton_id, owner))
            if after:
                anchor = connection.scalar(select(sort_date).where(unit.inventory_id == after))
                filters.append(literal(False) if anchor is None else
                               or_(sort_date < anchor, and_(sort_date == anchor, unit.inventory_id < after)))
            rows = connection.execute(select(*fields).where(*filters).order_by(
                sort_date.desc(), unit.inventory_id.desc()).limit(page_size + 1)).mappings().all()
        return {"pairs": [dict(row) for row in rows[:page_size]],
                "next_after": rows[page_size - 1]["inventory_id"] if len(rows) > page_size else None}

    @staticmethod
    def _items(connection, carton_id):
        rows = connection.execute(select(
                packing_items.c.assignment_id, packing_items.c.inventory_id, packing_items.c.packed_at,
                packing_items.c.owner,
                inventory_units.c.product_name, inventory_units.c.style_code,
                inventory_units.c.size, inventory_units.c.status,
            ).join(inventory_units, packing_items.c.inventory_id == inventory_units.c.inventory_id)
              .where(packing_items.c.carton_id == carton_id,
                     packing_items.c.state == "packed")
              .order_by(packing_items.c.packed_at, packing_items.c.inventory_id)).mappings().all()
        return [dict(row) for row in rows]

    @staticmethod
    def _confirmation(carton, items):
        return _fingerprint({"carton": dict(carton), "items": items})

    @staticmethod
    def _check_confirmation(expected, carton, items):
        if expected != IsolatedCartonPacking._confirmation(carton, items):
            raise ValueError("The carton changed. Refresh it before confirming.")

    @staticmethod
    def _check_editable(connection, carton):
        if carton["state"] not in ("open", "sealed"):
            raise ValueError("Only unshipped cartons can be changed.")
        carton_id = carton["carton_id"]
        shipment = connection.scalar(select(app_shipments.c.shipment_id).where(
            app_shipments.c.carton_id == carton_id, app_shipments.c.state != "failed",
        ).limit(1))
        sale = connection.scalar(select(app_sale_items.c.sale_id).join(
            packing_items, app_sale_items.c.inventory_id == packing_items.c.inventory_id,
        ).where(packing_items.c.carton_id == carton_id, packing_items.c.state == "packed",
                app_sale_items.c.released_at.is_(None)).limit(1))
        if shipment or sale:
            raise ValueError("This carton is linked to a sale or shipment. Review it there.")

    def rename(self, *, owner, carton_id, label, expected_label):
        owner, carton_id, label = _owner(owner), _carton_id(carton_id), _label(label)
        if not label:
            raise ValueError("Enter a carton name.")
        with self.engine.begin() as connection:
            begin_workflow_write(connection)
            carton = self._carton(connection, carton_id, owner)
            self._check_editable(connection, carton)
            if label != carton["label"]:
                if carton["label"] != expected_label:
                    raise ValueError("The carton name changed. Refresh it before saving.")
                connection.execute(packing_cartons.update().where(
                    packing_cartons.c.carton_id == carton_id).values(label=label))
                record_activity(connection, event_key=f"carton:rename:{uuid4().hex}",
                                kind="carton.rename", status="completed", severity="info",
                                title="Carton renamed", summary=label, action_url="/cartons",
                                detail=json.dumps({"carton_id": carton_id, "previous_name": carton["label"]}))
        return {"carton_id": carton_id, "label": label}

    def remove_pair(self, *, owner, carton_id, assignment_id, edit=False):
        owner, carton_id = _owner(owner), _carton_id(carton_id)
        if not isinstance(assignment_id, str) or not HEX_ID.fullmatch(assignment_id):
            raise ValueError("Choose the exact packed pair.")
        with self.engine.begin() as connection:
            begin_workflow_write(connection)
            carton = self._carton(connection, carton_id, owner, include_deleted=True)
            target = (packing_items.c.assignment_id == assignment_id,
                      packing_items.c.carton_id == carton_id, packing_items.c.owner == owner)
            item = connection.execute(select(packing_items).where(*target)).mappings().one_or_none()
            if item is None:
                raise KeyError("Packed pair was not found.")
            if item["state"] != "removed":
                if edit:
                    self._check_editable(connection, carton)
                if (not edit and carton["state"] != "open") or item["state"] != "packed":
                    raise ValueError("Only pairs in an open carton can be removed.")
                if carton["state"] == "sealed":
                    connection.execute(packing_cartons.update().where(
                        packing_cartons.c.carton_id == carton_id).values(state="open"))
                connection.execute(packing_items.update().where(*target, packing_items.c.state == "packed")
                                   .values(state="removed", unpacked_at=_now()))
                record_activity(connection, event_key=f"carton:remove:{assignment_id}",
                                kind="carton.remove", status="completed", severity="info",
                                title="Pair removed",
                                summary=f"{item['inventory_id']} removed from {carton['label'] or 'unnamed carton'}.",
                                action_url="/cartons")
        return {"carton_id": carton_id, "assignment_id": assignment_id, "state": "removed"}

    def delete_carton(self, *, owner, carton_id, confirmation=None):
        owner, carton_id = _owner(owner), _carton_id(carton_id)
        with self.engine.begin() as connection:
            begin_workflow_write(connection)
            carton = self._carton(connection, carton_id, owner, include_deleted=True)
            if carton["state"] != "deleted":
                if confirmation is None:
                    packed = connection.execute(select(packing_items.c.assignment_id).where(
                        packing_items.c.carton_id == carton_id, packing_items.c.state != "removed"
                    ).limit(1)).first()
                    if carton["state"] != "open" or packed:
                        raise ValueError("Only empty, open cartons can be deleted.")
                else:
                    self._check_editable(connection, carton)
                    items = self._items(connection, carton_id)
                    self._check_confirmation(confirmation, carton, items)
                    if any(item["owner"] != owner for item in items):
                        raise ValueError("Review carton ownership before deleting.")
                    connection.execute(packing_items.update().where(
                        packing_items.c.carton_id == carton_id, packing_items.c.state == "packed",
                        packing_items.c.owner == owner).values(state="removed", unpacked_at=_now()))
                connection.execute(packing_cartons.update().where(
                    packing_cartons.c.carton_id == carton_id).values(state="deleted"))
                record_activity(connection, event_key=f"carton:delete:{carton_id}",
                                kind="carton.delete", status="completed", severity="info",
                                title="Carton deleted", summary=carton["label"] or "Unnamed carton",
                                action_url="/cartons", detail=json.dumps({
                                    "carton_id": carton_id, "previous_state": carton["state"]}))
        return {"carton_id": carton_id, "state": "deleted"}

    def ship(self, *, owner, carton_id, confirmation):
        owner, carton_id = _owner(owner), _carton_id(carton_id)
        with self.engine.begin() as connection:
            begin_workflow_write(connection)
            carton = self._carton(connection, carton_id, owner)
            prior = connection.execute(select(carton_shipments).where(
                carton_shipments.c.carton_id == carton_id,
            )).mappings().one_or_none()
            if prior:
                if prior["owner"] != owner or prior["confirmed_carton"] != confirmation:
                    raise ValueError("This carton already has a shipment.")
                return {"shipment_id": prior["shipment_id"]}
            self._check_editable(connection, carton)
            items = self._items(connection, carton_id)
            self._check_confirmation(confirmation, carton, items)
            if not items:
                raise ValueError("Add a pair before marking the carton shipped.")
            for item in items:
                if item["owner"] != owner:
                    raise ValueError("Review carton ownership before shipping.")
                self._packable_unit(connection, item["inventory_id"])
            contents = [{key: item[key] for key in ("inventory_id", "product_name", "style_code", "size")}
                        for item in items]
            shipment_id = uuid4().hex
            connection.execute(carton_shipments.insert().values(
                shipment_id=shipment_id, carton_id=carton_id, owner=owner,
                carton_name=carton["label"], contents=json.dumps(contents, ensure_ascii=False),
                confirmed_carton=confirmation, shipped_at=_now()))
            connection.execute(packing_cartons.update().where(
                packing_cartons.c.carton_id == carton_id).values(state="shipped"))
            record_activity(connection, event_key=f"carton:shipped:{shipment_id}",
                            kind="shipment.create", status="completed", severity="info",
                            title="Carton shipped", summary=carton["label"] or "Unnamed carton",
                            action_url=f"/shipments?query={shipment_id}")
        return {"shipment_id": shipment_id}

    @staticmethod
    def _seal_assignments(connection, carton_id, owner):
        assignments = connection.execute(select(packing_items).where(
            packing_items.c.carton_id == carton_id,
        ).order_by(packing_items.c.assignment_id)).mappings().all()
        if any(row["owner"] != owner or row["state"] not in {"packed", "removed"}
               for row in assignments):
            raise ValueError("Carton contents need identity review before sealing.")
        ids = sorted(row["inventory_id"] for row in assignments if row["state"] == "packed")
        if len(ids) > 100:
            raise ValueError("Use smaller cartons with at most 100 pairs.")
        if not ids or len(ids) != len(set(ids)):
            raise ValueError("Pack at least one distinct physical pair before sealing.")
        return assignments, ids, _fingerprint({"assignments": [dict(row) for row in assignments]})

    @staticmethod
    def _seal_contents(connection, carton_id, owner):
        assignments, ids, assignment_fingerprint = IsolatedCartonPacking._seal_assignments(
            connection, carton_id, owner)
        active, fingerprint_rows = [], []
        for assignment in assignments:
            snapshot = {"assignment": dict(assignment)}
            if assignment["state"] == "packed":
                unit = IsolatedCartonPacking._unit(connection, assignment["inventory_id"])
                snapshot["unit"] = dict(unit)
                active.append({key: unit[key] for key in (
                    "inventory_id", "product_name", "style_code", "size", "status")})
            fingerprint_rows.append(snapshot)
        active.sort(key=lambda item: item["inventory_id"])
        return active, _fingerprint({"contents": fingerprint_rows}), assignment_fingerprint

    def review_seal(self, *, owner, carton_id):
        owner, carton_id = _owner(owner), _carton_id(carton_id)
        with self.engine.connect() as connection:
            carton = self._carton(connection, carton_id, owner)
            if carton["state"] != "open":
                raise ValueError("This carton is not open.")
            items, contents_fingerprint, _ = self._seal_contents(connection, carton_id, owner)
        token = self._seal_signer.dumps({
            "owner": owner, "carton_id": carton_id,
            "carton": _fingerprint(carton), "contents": contents_fingerprint,
        })
        return {"scope": self.scope, "carton_id": carton_id,
                "state": "open", "items": items, "review_token": token,
                "expires_in_seconds": REVIEW_SECONDS}

    def confirm_seal(self, *, owner, carton_id, request_id, review_token=None,
                     physical_contents_confirmed=None, fit_confirmed=None,
                     expected_inventory_ids=_DIRECT):
        owner, carton_id, request_id = _owner(owner), _carton_id(carton_id), _request_id(request_id)
        direct = expected_inventory_ids is not _DIRECT
        if direct:
            if not isinstance(expected_inventory_ids, list) or not 1 <= len(expected_inventory_ids) <= 100:
                raise ValueError("Seal a carton with at least one pair.")
            expected_inventory_ids = sorted(_inventory_id(value) for value in expected_inventory_ids)
        elif physical_contents_confirmed is not True or fit_confirmed is not True:
            raise ValueError("Confirm every exact physical pair and safe fit with cushioning.")
        event_key = f"carton:seal:{request_id}"
        with self.engine.connect() as connection:
            begin_workflow_write(connection)
            try:
                prior = connection.execute(select(activity_events).where(
                    activity_events.c.event_key == event_key,
                )).mappings().one_or_none()
                carton = self._carton(connection, carton_id, owner)
                if prior is not None:
                    try:
                        detail = json.loads(prior["detail"])
                    except (TypeError, ValueError):
                        detail = None
                    if (prior["kind"] != "carton.seal" or prior["status"] != "completed"
                            or not isinstance(detail, dict) or detail.get("owner") != owner
                            or detail.get("carton_id") != carton_id):
                        raise ValueError("This request ID belongs to another or changed seal action.")
                    _, ids, assignment_fingerprint = self._seal_assignments(
                        connection, carton_id, owner)
                    if (detail.get("carton_id") != carton_id
                            or detail.get("inventory_ids") != ids
                            or detail.get("assignments") != assignment_fingerprint
                            or (direct and expected_inventory_ids != ids)
                            or carton["state"] != "sealed"):
                        raise ValueError("This request ID belongs to another or changed seal action.")
                    result = {"carton_id": carton_id, "state": "sealed",
                              "inventory_ids": ids, "sealed_at": prior["occurred_at"],
                              "created": False}
                else:
                    items, contents_fingerprint, assignment_fingerprint = self._seal_contents(
                        connection, carton_id, owner)
                    ids = [item["inventory_id"] for item in items]
                    if direct:
                        if carton["state"] != "open" or expected_inventory_ids != ids:
                            raise ValueError("Carton contents changed. Refresh before sealing.")
                    else:
                        try:
                            if not isinstance(review_token, str) or len(review_token) > 1200:
                                raise BadSignature("invalid")
                            reviewed = self._seal_signer.loads(review_token, max_age=REVIEW_SECONDS)
                        except (BadSignature, SignatureExpired):
                            raise ValueError("Review this carton again before sealing.") from None
                        if (carton["state"] != "open" or not isinstance(reviewed, dict)
                                or reviewed.get("owner") != owner or reviewed.get("carton_id") != carton_id
                                or reviewed.get("carton") != _fingerprint(carton)
                                or reviewed.get("contents") != contents_fingerprint):
                            raise ValueError("Carton or contents changed. Review it again.")
                    changed = connection.execute(packing_cartons.update().where(
                        packing_cartons.c.carton_id == carton_id,
                        packing_cartons.c.owner == owner,
                        packing_cartons.c.state == "open",
                    ).values(state="sealed"))
                    if changed.rowcount != 1:
                        raise ValueError("Carton changed. Review it again.")
                    event = record_activity(connection, event_key=event_key,
                        kind="carton.seal", status="completed", severity="info",
                        title="Carton sealed",
                        summary=f"Carton {carton_id} sealed with {len(ids)} pair(s).",
                        detail=json.dumps({"owner": owner, "carton_id": carton_id,
                                           "inventory_ids": ids, "assignments": assignment_fingerprint},
                                          sort_keys=True, separators=(",", ":")),
                        action_url="/cartons")
                    result = {"carton_id": carton_id, "state": "sealed",
                              "inventory_ids": ids, "sealed_at": event["occurred_at"],
                              "created": True}
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return result

    def review_pack(self, *, owner, carton_id, inventory_id):
        owner, carton_id, inventory_id = (_owner(owner), _carton_id(carton_id),
                                           _inventory_id(inventory_id))
        with self.engine.connect() as connection:
            carton = self._carton(connection, carton_id, owner)
            unit = self._packable_unit(connection, inventory_id)
            active = self._active(connection, inventory_id)
        if carton["state"] != "open":
            raise ValueError("This carton is not open.")
        if active is not None:
            raise ValueError("This unit is already packed in a carton.")
        token = self._signer.dumps({"owner": owner, "carton_id": carton_id,
                                    "inventory_id": inventory_id,
                                    "carton": _fingerprint(carton),
                                    "unit": _fingerprint(unit)})
        return {"scope": self.scope, "carton_id": carton_id,
                "inventory_id": inventory_id, "product_name": unit["product_name"],
                "style_code": unit["style_code"], "size": unit["size"],
                "status": unit["status"], "review_token": token,
                "expires_in_seconds": REVIEW_SECONDS}

    def confirm_pack(self, *, owner, carton_id, inventory_id, request_id,
                     review_token=_DIRECT, physical_pair_confirmed=None, fit_confirmed=None,
                     edit=False):
        owner, carton_id, inventory_id, request_id = (
            _owner(owner), _carton_id(carton_id), _inventory_id(inventory_id),
            _request_id(request_id),
        )
        direct = review_token is _DIRECT
        if not direct and (physical_pair_confirmed is not True or fit_confirmed is not True):
            raise ValueError("Confirm the exact physical pair and its fit with cushioning.")
        with self.engine.connect() as connection:
            begin_workflow_write(connection)
            try:
                prior = connection.execute(select(packing_items).where(
                    packing_items.c.pack_request_id == request_id,
                )).mappings().one_or_none()
                if prior is not None:
                    if (prior["owner"] != owner or prior["carton_id"] != carton_id
                            or prior["inventory_id"] != inventory_id):
                        raise ValueError("This request ID belongs to another pack action.")
                    result = dict(prior)
                else:
                    carton = self._carton(connection, carton_id, owner)
                    unit = self._packable_unit(connection, inventory_id)
                    if edit:
                        self._check_editable(connection, carton)
                    elif carton["state"] != "open":
                        raise ValueError("This carton is not open.")
                    if not direct:
                        try:
                            if not isinstance(review_token, str) or len(review_token) > 1200:
                                raise BadSignature("invalid")
                            reviewed = self._signer.loads(review_token, max_age=REVIEW_SECONDS)
                        except (BadSignature, SignatureExpired):
                            raise ValueError("Review this pair again before packing.") from None
                        if (not isinstance(reviewed, dict) or reviewed.get("owner") != owner
                                or reviewed.get("carton_id") != carton_id
                                or reviewed.get("inventory_id") != inventory_id
                                or reviewed.get("carton") != _fingerprint(carton)
                                or reviewed.get("unit") != _fingerprint(unit)):
                            raise ValueError("Carton or unit changed. Review it again.")
                    if self._active(connection, inventory_id) is not None:
                        raise ValueError("This unit is already packed in a carton.")
                    if carton["state"] == "sealed":
                        connection.execute(packing_cartons.update().where(
                            packing_cartons.c.carton_id == carton_id).values(state="open"))
                    result = {"assignment_id": uuid4().hex, "carton_id": carton_id,
                              "inventory_id": inventory_id, "pack_request_id": request_id,
                              "owner": owner, "state": "packed", "packed_at": _now(),
                              "unpacked_at": None}
                    connection.execute(packing_items.insert().values(**result))
                    record_activity(connection, event_key=f"carton:pack:{request_id}",
                                    kind="carton.pack", status="completed", severity="info",
                                    title="Pair packed",
                                    summary=f"{inventory_id} packed in {carton['label'] or 'unnamed carton'}.",
                                    action_url="/cartons")
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return {key: result[key] for key in (
            "assignment_id", "carton_id", "inventory_id", "state", "packed_at")}
