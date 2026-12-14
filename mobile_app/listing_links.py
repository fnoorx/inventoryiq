"""Reviewed listing associations in a separate SQLite DB and copied Sales tab.

Only supplied, materialized listing evidence is accepted. No provider transport,
credentials or default database/Sheet adapter can be selected by this module.
"""

from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import secrets
from uuid import uuid4

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import false, select, update

from mobile_app.direct_sales import CopiedSalesSheet, _owner, _uuid4
from services.activity_events import record_activity
from services.database_config import DEFAULT_SQLITE_PATH
from services.database_tables import activity_events, inventory_audit, inventory_units
from services.inventory_repository import audit_text, is_valid_inventory_id
from services.sheets import resolve_sheet_columns


def _hash(value):
    return sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


@dataclass(frozen=True)
class CopiedListing:
    listing_id: str
    style_code: str
    size: str
    inventory_type: str
    status: str = "ACTIVE"

    def __post_init__(self):
        if (not isinstance(self.listing_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", self.listing_id)
                or any(not isinstance(value, str) or not value.strip() or len(value) > 128
                       or any(ord(c) < 32 for c in value)
                       for value in (self.style_code, self.size))
                or self.inventory_type not in {"STANDARD", "FLEX"}
                or self.status != "ACTIVE"):
            raise ValueError("Use complete active copied listing evidence.")


class IsolatedListingLinks:
    def __init__(self, *, engine, scope, test_database_path, sheet, listings):
        path = Path(test_database_path).resolve()
        default = DEFAULT_SQLITE_PATH.resolve()
        if (scope != "isolated_test" or engine.dialect.name != "sqlite"
                or not engine.url.database or engine.url.query
                or engine.url.database == ":memory:"
                or Path(engine.url.database).resolve() != path or not path.is_file()
                or path == default or (default.is_file() and path.samefile(default))):
            raise ValueError("Listing links require an existing separate SQLite test database.")
        if (type(sheet) is not CopiedSalesSheet or type(listings) is not tuple
                or len(listings) > 20000 or any(type(item) is not CopiedListing for item in listings)
                or len({item.listing_id for item in listings}) != len(listings)):
            raise ValueError("Use a copied Sales tab and unique materialized listings.")
        self.engine, self.sheet = engine, sheet
        self.listings = {item.listing_id: item for item in listings}
        self._signer = URLSafeTimedSerializer(secrets.token_bytes(32), salt="test-listing-link")
        self.snapshots = path.parent / (path.name + ".manual-snapshots")

    def _rows(self, connection):
        return [dict(row) for row in connection.execute(select(inventory_units).order_by(
            inventory_units.c.inventory_id)).mappings()]

    def _plan(self, rows, sheet, inventory_id, listing_id):
        if not is_valid_inventory_id(inventory_id):
            raise ValueError("Use an exact permanent inventory ID.")
        listing = self.listings.get(listing_id)
        if listing is None:
            raise ValueError("Listing is absent from the copied active evidence.")
        by_id = {row["inventory_id"]: row for row in rows}
        unit = by_id.get(inventory_id)
        if (unit is None or unit["identity_hold"] or unit["sheet_pending_fields"]
                or unit["sheet_sync_status"] != "synced"
                or unit["status"].lower() not in {"pending", "inventory", "consigned"}):
            raise ValueError("The target needs a synced, available test unit without holds.")
        # Same normalization as existing listing matching: dashes and two-part sizes.
        from services.stockx_order_sheet_sync import sizes_match
        if (unit["style_code"].replace("-", "").upper() != listing.style_code.replace("-", "").upper()
                or not sizes_match(unit["size"], listing.size)):
            raise ValueError("Copied listing style or size differs from the test unit.")
        if unit["stockx_listing_id"] == listing_id:
            raise ValueError("The listing is already linked to this test unit.")
        changes = {}
        for other in rows:
            if other["stockx_listing_id"] == listing_id:
                changes[other["inventory_id"]] = {"stockx_listing_id": None}
        changes[inventory_id] = {"stockx_listing_id": listing_id,
            "status": "Consigned" if listing.inventory_type == "FLEX" else "Inventory"}
        columns = resolve_sheet_columns(sheet[0], required=(
            "inventory_id", "style_code", "size", "status", "stockx_listing_id"))
        ids = [row[columns["inventory_id"] - 1] if len(row) >= columns["inventory_id"] else ""
               for row in sheet[1:]]
        expected = [row[:] for row in sheet]
        for target, fields in changes.items():
            old = by_id[target]
            if old["identity_hold"] or old["sheet_pending_fields"] or old["sheet_sync_status"] != "synced":
                raise ValueError("Every affected unit must be synced and free of holds.")
            if ids.count(target) != 1:
                raise ValueError("Each affected inventory ID needs exactly one copied Sheet row.")
            index = ids.index(target) + 1
            row = expected[index]
            # Full relevant identity and expected old values, never a remembered row number.
            for field in ("style_code", "size", "status", "stockx_listing_id"):
                column = columns[field] - 1
                shown = row[column] if len(row) > column else ""
                if shown != str(old[field] or ""):
                    raise ValueError("Copied Sheet identity or old values conflict with the database.")
            for field, value in fields.items():
                column = columns[field] - 1
                while len(row) <= column:
                    row.append("")
                row[column] = str(value or "")
        return changes, expected

    def review(self, *, owner, inventory_id, listing_id):
        owner = _owner(owner)
        with self.sheet._lock, self.engine.connect() as connection:
            rows, sheet = self._rows(connection), self.sheet.get_all_values()
            changes, _ = self._plan(rows, sheet, inventory_id, listing_id)
        plan = {"owner": owner, "inventory_id": inventory_id, "listing_id": listing_id,
                "before": _hash([rows, sheet]), "listing": _hash(asdict(self.listings[listing_id]))}
        by_id = {row["inventory_id"]: row for row in rows}
        return {"scope": "isolated_test", "inventory_id": inventory_id, "listing_id": listing_id,
                "changes": [{"inventory_id": target, "field": field,
                    "old_value": by_id[target][field], "new_value": value}
                    for target, fields in changes.items() for field, value in fields.items()
                    if by_id[target][field] != value],
                "review_token": self._signer.dumps(plan), "expires_in_seconds": 600}

    def _snapshot(self, request_id, stage, rows, sheet):
        self.snapshots.mkdir(exist_ok=True)
        with (self.snapshots / f"{request_id}-{stage}.json").open("x", encoding="utf-8") as output:
            json.dump({"inventory": rows, "sheet": sheet}, output, default=str)

    def status(self, *, owner, request_id):
        owner, request_id = _owner(owner), _uuid4(request_id)
        with self.engine.connect() as connection:
            row = connection.execute(select(activity_events).where(
                activity_events.c.event_key == f"listing-link:{request_id}")).mappings().one_or_none()
        if row is None:
            return None
        detail = json.loads(row["detail"])
        if detail["owner"] != owner:
            return None
        return {"request_id": request_id, "status": row["status"],
                "inventory_id": detail["inventory_id"], "listing_id": detail["listing_id"]}

    def confirm(self, *, owner, inventory_id, listing_id, request_id, review_token):
        owner, request_id = _owner(owner), _uuid4(request_id)
        with self.sheet._lock:
            prior = self.status(owner=owner, request_id=request_id)
            if prior is not None:
                if (prior["inventory_id"], prior["listing_id"]) != (inventory_id, listing_id):
                    raise ValueError("The request UUID belongs to another listing link.")
                return prior
            try:
                reviewed = self._signer.loads(review_token, max_age=600)
            except (BadSignature, TypeError):
                raise ValueError("Review the test listing link again.") from None
            with self.engine.begin() as connection:
                # Acquire SQLite's writer lock before reading the reviewed state,
                # including engines that do not install an explicit BEGIN hook.
                connection.execute(update(inventory_units).where(false()).values(updated_at=""))
                rows, sheet = self._rows(connection), self.sheet.get_all_values()
                if (not isinstance(reviewed, dict) or reviewed.get("owner") != owner
                        or reviewed.get("inventory_id") != inventory_id or reviewed.get("listing_id") != listing_id
                        or reviewed.get("before") != _hash([rows, sheet])
                        or listing_id not in self.listings
                        or reviewed.get("listing") != _hash(asdict(self.listings[listing_id]))):
                    raise ValueError("Test inventory or copied Sheet changed; review again.")
                changes, expected = self._plan(rows, sheet, inventory_id, listing_id)
                self._snapshot(request_id, "before", rows, sheet)
                now = datetime.now(timezone.utc).isoformat()
                by_id = {row["inventory_id"]: row for row in rows}
                undo = []
                for target, fields in changes.items():
                    for field, value in fields.items():
                        if by_id[target][field] == value:
                            continue
                        undo.append({"inventory_id": target, "field": field,
                                     "old_value": by_id[target][field], "new_value": value})
                        connection.execute(inventory_audit.insert().values(
                            audit_id=uuid4().hex,
                            inventory_id=target, field=field, old_value=audit_text(by_id[target][field]),
                            new_value=audit_text(value), source="app_test_listing_link", changed_at=now))
                    connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == target).values(
                        **fields, sheet_sync_status="retry_pending",
                        sheet_pending_fields=",".join(sorted(fields)), updated_at=now))
                record_activity(connection, event_key=f"listing-link:{request_id}", kind="manual.listing_link",
                    status="needs_review", severity="warning", title="Test listing link saved",
                    summary=f"Reviewed test listing association for {inventory_id}.",
                    detail=json.dumps({"owner": owner, "inventory_id": inventory_id,
                        "listing_id": listing_id, "undo": undo}), action_url=f"/stock/{inventory_id}")
            # Claim and DB changes are durable before the fake Sheet attempt.
            try:
                updates = []
                from services.sheets import column_letter
                for index, (old, new) in enumerate(zip(sheet, expected), 1):
                    for column, value in enumerate(new, 1):
                        if column > len(old) or value != old[column - 1]:
                            updates.append({"range": f"{column_letter(column)}{index}", "values": [[value]]})
                self.sheet.batch_update(updates, value_input_option="USER_ENTERED")
                after = self.sheet.get_all_values()
                if after != expected:
                    raise ValueError("Whole copied tab verification failed.")
                with self.engine.begin() as connection:
                    current = self._rows(connection)
                    intended = [dict(row) for row in rows]
                    for row in intended:
                        target = row["inventory_id"]
                        if target in changes:
                            row.update(changes[target], sheet_sync_status="retry_pending",
                                       sheet_pending_fields=",".join(sorted(changes[target])), updated_at=now)
                    if current != intended:
                        raise ValueError("Inventory changed during copied Sheet mirror.")
                    for target in changes:
                        connection.execute(update(inventory_units).where(inventory_units.c.inventory_id == target).values(
                            sheet_sync_status="synced", sheet_pending_fields=None, sheet_sync_error=None,
                            sheet_synced_at=now))
                    connection.execute(update(activity_events).where(
                        activity_events.c.event_key == f"listing-link:{request_id}").values(
                            status="succeeded", severity="info"))
                    self._snapshot(request_id, "after", self._rows(connection), after)
            except Exception:
                # Never repeat a possible write after an uncertain Sheet reply.
                pass
            return self.status(owner=owner, request_id=request_id)
