"""Business alert policy. Only fixed category codes leave the backend."""

import re


# Copy is repeated in the push-only service worker so arbitrary remote text,
# amounts, identifiers and URLs can never reach the lock screen.
ALERTS = {
    "sale": ("Sale recorded", "Open Activity for the pair and payout.", False, False, "/activity"),
    "sync": ("Sync needs attention", "Open Operations to resolve it.", False, False, "/operations"),
    "repricer": ("Repricer needs attention", "Open Repricer to review it.", False, False, "/repricer"),
    "job": ("A job needs attention", "Open Activity to review it.", False, False, "/activity"),
    "scan": ("Scan ready", "Open Research for the results.", True, True, "/research"),
    "scan_issue": ("Scan needs attention", "Open Research to review it.", True, False, "/research"),
    "digest": ("Daily summary ready", "Open Activity for your summary.", True, True, "/activity"),
    "generic": ("InventoryIQ", "You have a new update. Open Activity to review.", False, False, "/activity"),
    "routine": ("InventoryIQ", "You have a new update. Open Activity to review.", True, True, "/activity"),
}
SCANS = frozenset({"feed.scan", "launch", "brand_catalogue", "catalogue.check", "catalogue.bulk"})
JOBS = frozenset({"inventory_daily", "stockx_orders", "repricer_morning", "repricer_evening", "activity_digest"})
QUIET_KINDS = frozenset({"inventory.edited", "inventory.lifecycle", "inventory.received",
    "inventory.sync_resolution_result", "carton.create", "carton.pack", "carton.seal", "carton.remove", "carton.delete",
    "shipment.create", "shipment.update", "sale.sheet_mirror", "sale.net_complete",
    "sale.direct", "manual.listing_link"})


def notification_code(event):
    """Select a category, or None for starts, internal records and no changes."""
    kind, status = event.get("kind", ""), event.get("status")
    if (kind.endswith("_journal") or ".journal" in kind or kind in {"notification", "catalogue.bulk_page"}
            or status == "started"):
        return None
    attention = status in {"failed", "needs_review"}
    if kind in SCANS:
        return "scan_issue" if attention else "scan" if status in {"completed", "succeeded"} else None
    if attention:
        if "repricer" in kind:
            return "repricer"
        if any(word in kind for word in ("sync", "sheet", "reconcile", "listing_link", "inventory_daily", "stockx_orders")):
            return "sync"
        return "job" if kind in JOBS or kind.startswith("manual.") else "generic"
    if status not in {"completed", "succeeded", "skipped"}:
        return None
    if kind in {"stockx_orders", "manual.stockx_orders", "manual.order_sync"}:
        # Counts are emitted by the reviewed job adapter, not inferred from
        # product names or provider text. A successful empty poll is quiet.
        detail = event.get("detail") or ""
        return "sale" if re.search(r"(?m)^Recorded sales: [1-9][0-9]*$", detail) else None
    if kind == "activity.digest":
        return "digest"
    if kind in JOBS or kind in QUIET_KINDS or kind.startswith("repricer"):
        return None
    return "routine"


def is_routine(code):
    return ALERTS[code][3]


def device_alert_enabled(code, routine_enabled, preferences):
    """Older subscriptions inherit the consent they already granted."""
    return preferences.get(code, not is_routine(code) or routine_enabled)


def delivery_payload(code, event_id):
    if code not in ALERTS or type(event_id) is not int or not 1 <= event_id <= 2**53 - 1:
        raise ValueError("Use a known notification category and Activity event.")
    return {"version": 1, "code": code, "event_id": event_id}
