"""Read saved outcomes and point Activity to the exact workflow when possible."""

import json
import re
from datetime import datetime

from sqlalchemy import inspect, select

from services.database_tables import app_job_runs, app_sale_items, app_sales, inventory_units, repricer_decisions, repricer_runs
from services.repricer_log import UNRESOLVED_LIVE


_ID = r"INV-(?!0+$)(?:[0-9]{6}|[1-9][0-9]{6,})"
_REQUEST = r"[a-f0-9]{32}"
_PAIR_PATH = re.compile(rf"(?:/stock/|/operations\?resolve=|/(?:receiving|direct-sales)\?retry=)({_ID})")
_SALE_PATH = re.compile(rf"/direct-sales\?sale=({_REQUEST})")
_SALE_KEY = re.compile(rf"direct-sale:({_REQUEST}):(saved|mirror)")
_REPRICER_KEY = re.compile(rf"(?:repricer\.run:({_REQUEST})|repricer-exception:({_REQUEST}):result)")
_RUN_LINE = re.compile(rf"^Run: ({_REQUEST})$", re.MULTILINE)
_ONLY_PRICE_CHECKS = re.compile(r"^Price verification only: [1-9]\d*$", re.MULTILINE)
_DECREASE_COUNT = re.compile(r"^Suggested decreases: ([1-9]\d*)$", re.MULTILINE)
_CATALOGUE_PATH = re.compile(rf"/research\?catalogue={_REQUEST}")
_RECEIPT_KEY = re.compile(rf"(?:receiving:{_REQUEST}:mirror|receiving-retry:{_REQUEST}:result)")
_FEED_SCAN = re.compile(rf"feed:({_REQUEST}):(not_started|timeout|failed)")
VERIFIABLE_KINDS = (
    "inventory.received", "inventory.received_reconciliation", "manual.sheet_retry",
    "repricer", "repricer.exception", "feed.scan",
)
_CHECKED_PRICE_NOTES = frozenset({
    "Owner recheck verified the StockX operation and new ask.",
    "Owner recheck found StockX rejected the operation.",
    "Owner reviewed: old ask unchanged and no pending operation.",
    "Owner reviewed: proposed ask present without a matching operation ID.",
})


class ActivityActions:
    def __init__(self, connection, events, features, sale_owner):
        self.connection = connection
        self.events = events
        self.features = features
        self.sale_owner = sale_owner
        self.schema = inspect(connection)

    @staticmethod
    def _action(label, path=None, status=None, *, task=False, waiting=False, verified=False):
        action = {"label": label, "path": path, "status": status}
        if task:
            action["requires_resolution"] = True
        if waiting:
            action["waiting"] = True
        if verified:
            action["resolution_verified"] = True
        return action

    @staticmethod
    def _after(value, event):
        try:
            checked = datetime.fromisoformat(value)
            occurred = datetime.fromisoformat(event["occurred_at"])
            return checked.tzinfo is not None and occurred.tzinfo is not None and checked >= occurred
        except (ValueError, TypeError):
            return False

    def _sale(self, event, pair, path):
        if not self.sale_owner or not all(
                self.schema.has_table(name) for name in ("app_sales", "app_sale_items")):
            return None
        exact = _SALE_PATH.fullmatch(path)
        keyed = _SALE_KEY.fullmatch(event["event_key"])
        payout_sale = None
        if event["kind"] in {"sale.net_complete", "sale.sheet_retry"}:
            try:
                detail = json.loads(event.get("detail") or "{}")
                if isinstance(detail, dict) and detail.get("inventory_id") == pair:
                    payout_sale = detail.get("sale_id")
            except ValueError:
                pass
        # Keep old events bound to their original sale even if the unit was sold again.
        if exact:
            match = app_sales.c.sale_id == exact[1]
        elif keyed:
            column = app_sales.c.request_id if keyed[2] == "saved" else app_sales.c.sale_id
            match = column == keyed[1]
        elif isinstance(payout_sale, str) and re.fullmatch(_REQUEST, payout_sale):
            match = app_sales.c.sale_id == payout_sale
        elif pair and event["kind"] == "sale.sheet_retry":
            return self._action("Review Sheet retry", f"/direct-sales?retry={pair}", task=True)
        else:
            return None
        statement = select(app_sales.c.sale_id, app_sales.c.state, app_sales.c.net_received, app_sales.c.mirror_state,
                           app_sale_items.c.inventory_id, app_sale_items.c.released_at).join(
            app_sale_items, app_sale_items.c.sale_id == app_sales.c.sale_id).where(
                match, app_sales.c.owner == self.sale_owner, app_sales.c.channel == "direct")
        if pair:
            statement = statement.where(app_sale_items.c.inventory_id == pair)
        rows = self.connection.execute(statement.limit(2)).mappings().all()
        if len(rows) != 1:
            return None
        sale = rows[0]
        sale_path = f"/direct-sales?sale={sale['sale_id']}"
        if sale["state"] != "sold" or sale["released_at"] is not None:
            return self._action("View history", status="This sale is no longer active.",
                                verified=sale["state"] == "cancelled" or sale["released_at"] is not None)
        if sale["net_received"] is None:
            return self._action("Add payout", sale_path, "Sale saved. Payout pending.", task=True)
        if sale["mirror_state"] == "synced":
            return self._action("Open sale", sale_path, "Sale and Sheet update saved.", verified=True)
        if sale["mirror_state"] == "reconciliation_required":
            if pair and "comparison" in self.features:
                return self._action("Compare App and Sheet", f"/operations?resolve={pair}",
                                    "The saved sale needs Sheet reconciliation.", task=True)
            return self._action("Open sale", sale_path, "The saved sale needs Sheet reconciliation.", task=True)
        return self._action("Review Sheet retry", f"/direct-sales?retry={sale['inventory_id']}",
                            "Sale saved. Sheet update pending.", task=True)

    def _receipt(self, event, pair):
        if not pair or "receiving" not in self.features or not self.schema.has_table("inventory_units"):
            return None
        if not (_RECEIPT_KEY.fullmatch(event["event_key"]) or event["kind"] == "inventory.received_reconciliation"):
            return None
        unit = self.connection.execute(select(inventory_units.c.status, inventory_units.c.sheet_pending_fields,
                                              inventory_units.c.identity_hold, inventory_units.c.sheet_sync_status,
                                              inventory_units.c.sheet_synced_at).where(
            inventory_units.c.inventory_id == pair)).first()
        if unit is None or unit.status != "Inventory" or unit.identity_hold:
            return None
        if "status" not in (unit.sheet_pending_fields or "").split(","):
            return self._action("Open pair", f"/stock/{pair}", "The saved receipt has no pending status update.",
                                verified=unit.sheet_sync_status == "synced" and self._after(unit.sheet_synced_at, event))
        if self.connection.scalar(select(self.events.c.id).where(
                self.events.c.kind == "inventory.received_reconciliation", self.events.c.detail == pair).limit(1)) is not None:
            if "comparison" in self.features:
                return self._action("Compare App and Sheet", f"/operations?resolve={pair}", task=True)
            return None
        return self._action("Review Sheet retry", f"/receiving?retry={pair}", "Pair received. Sheet update pending.", task=True)

    def _repricer(self, event):
        key = _REPRICER_KEY.fullmatch(event["event_key"])
        run = (key[1] or key[2]) if key else None
        if not run:
            match = _RUN_LINE.search(event.get("detail") or "")
            run = match[1] if match else None
        if not run or not self.schema.has_table("repricer_decisions"):
            return None
        decisions = self.connection.execute(select(
            repricer_decisions.c.action, repricer_decisions.c.live_status, repricer_decisions.c.live_note,
        ).where(repricer_decisions.c.run_id == run)).all()
        statuses = {row.live_status for row in decisions}
        if "repricer_checks" in self.features and UNRESOLVED_LIVE.intersection(statuses):
            return self._action("Check StockX", f"/operations?check_run={run}", "A saved price update needs verification.", task=True)
        status = None
        verified = False
        if event["kind"] == "repricer.exception" and len(decisions) == 1:
            row = decisions[0]
            status = {"confirmed": "StockX price change verified.", "failed": "StockX price change did not apply.",
                      "held": "Price change held."}.get(row.live_status)
            verified = row.live_status == "confirmed" or (
                row.live_status == "failed" and row.live_note in _CHECKED_PRICE_NOTES)
        elif _ONLY_PRICE_CHECKS.search(event.get("detail") or ""):
            changes = [row for row in decisions if row.action == "would_lower"]
            expected = _DECREASE_COUNT.search(event["detail"])
            verified = bool(expected and expected[1] == str(len(changes))) and all(
                row.live_status == "confirmed" or (row.live_status == "failed" and row.live_note in _CHECKED_PRICE_NOTES)
                for row in changes)
            if verified:
                status = "All price outcomes from this run were verified."
        if "repricer_reports" in self.features and self.schema.has_table("repricer_runs") and self.connection.scalar(
                select(repricer_runs.c.run_id).where(repricer_runs.c.run_id == run)):
            return self._action("Open repricer run", f"/repricer?run={run}", status, verified=verified)
        return self._action("View result", status=status, verified=verified) if status else None

    def _feed(self, event):
        if not _FEED_SCAN.fullmatch(event["event_key"]):
            return None
        completed = self.connection.scalar(select(self.events.c.id).where(
            self.events.c.kind == "feed.scan", self.events.c.status == "completed",
            self.events.c.event_key.like("feed:%:result"), self.events.c.id > event["id"]).limit(1))
        path = "/research#feed-scan-box"
        if completed is not None:
            return self._action("Open FEED results", path, "A later FEED scan completed.", verified=True)
        if "feed_scan" not in self.features:
            return self._action("Open FEED controls", path, "FEED scanning is disabled on this server.", task=True, waiting=True)
        try:
            detail = json.loads(event.get("detail") or "{}")
        except ValueError:
            detail = None
        if isinstance(detail, dict) and detail.get("reason") == "queue_failed":
            return self._action("Open FEED controls", path, "InventoryIQ could not queue the scan. Retry from Research.", task=True)
        return self._action("Open FEED controls", path,
                            "Wake the Windows PC and check the FEED sign-in, then tap Retry scan.",
                            task=True, waiting=True)

    def for_event(self, event):
        path, kind = event.get("action_url") or "", event["kind"]
        pair_match = _PAIR_PATH.fullmatch(path)
        pair = pair_match[1] if pair_match else None
        if kind.startswith("sale."):
            action = self._sale(event, pair, path)
            if action:
                return action
        if kind in {"inventory.received", "inventory.received_reconciliation"}:
            action = self._receipt(event, pair)
            if action:
                return action
        if kind.startswith("repricer"):
            action = self._repricer(event)
            if action:
                return action
        if kind == "feed.scan":
            action = self._feed(event)
            if action:
                return action
        if kind == "notification" and event["status"] in {"failed", "needs_review"}:
            return self._action("Open notifications", "/settings#push-title", "Check the notification settings for this device.")
        if kind.startswith("catalogue.") and event["status"] in {"failed", "needs_review"}:
            if "catalogue" not in self.features:
                return self._action("Open Research", "/research", "FEED market checks are disabled on this server.",
                                    task=True, waiting=True)
            if _CATALOGUE_PATH.fullmatch(path):
                return self._action("Review FEED check", path, event["summary"])
            if event["title"] == "Catalogue check timed out":
                return self._action("Open FEED market check", "/research#catalogue-check-card",
                                    "Check the Windows catalogue worker before running a fresh check.", waiting=True)
            return self._action("Open FEED market check", "/research#catalogue-check-card", event["summary"])
        if kind == "manual.inventory_daily" and "manual_sync" in self.features and event["status"] in {"failed", "needs_review"}:
            return self._action("Review inventory sync", "/operations?task=sync", event["summary"])
        if event["event_key"].startswith("job:") and self.schema.has_table("app_job_runs"):
            saved = self.connection.execute(select(app_job_runs.c.status).where(
                app_job_runs.c.slot_id == event["event_key"][4:], app_job_runs.c.job_name == kind)).first()
            if saved:
                state = {"failed": "Saved job result: failed.", "needs_review": "Saved job result: needs review.",
                         "succeeded": "Saved job result: completed.", "skipped": "Saved job result: skipped."}.get(saved.status)
                if kind == "inventory_daily" and "manual_sync" in self.features:
                    return self._action("Review inventory sync", "/operations?task=sync", state)
                return self._action("View job result", status=state)
        if pair:
            if "comparison" in self.features and (
                    path.startswith("/operations?") or kind == "inventory.received_reconciliation"):
                return self._action("Compare App and Sheet", f"/operations?resolve={pair}")
            if "sheet_retry" in self.features and kind == "manual.sheet_retry":
                if self.schema.has_table("inventory_units"):
                    state = self.connection.execute(select(inventory_units.c.sheet_sync_status,
                                                          inventory_units.c.identity_hold, inventory_units.c.sheet_synced_at).where(
                        inventory_units.c.inventory_id == pair)).first()
                    if state and state.sheet_sync_status == "synced" and not state.identity_hold:
                        return self._action("Open pair", f"/stock/{pair}", "The pair’s Sheet update is saved.",
                                            verified=self._after(state.sheet_synced_at, event))
                return self._action("Review Sheet retry", f"/operations?retry={pair}", task=True)
            return self._action("Open pair", f"/stock/{pair}")
        if path.startswith("/") and not path.startswith("//") and not re.search(r"[\\\x00-\x20\x7f]", path):
            if path == "/activity":
                return self._action("View result")
            label = {"/operations": "Open Operations", "/research": "Open Research",
                     "/repricer": "Open repricer", "/cartons": "Open cartons"}.get(path, "Open in InventoryIQ")
            return self._action(label, path)
        return None
