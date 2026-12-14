"""Durable Activity-backed coordination of one bounded FEED page at a time."""
from __future__ import annotations

import json
import re

from sqlalchemy import func, select

from mobile_app.catalogue_bridge import _date, _discount, _now, _uuid, encode
from mobile_app.catalogue_bulk_protocol import parse_result, request_message
from services.database_tables import activity_events


def _event(bridge, key):
    with bridge.engine.connect() as connection:
        return connection.execute(select(activity_events.c.detail).where(
            activity_events.c.event_key == key)).scalar_one_or_none()


def submit(bridge, *, owner, request_id, snapshot_id, discount_percent):
    if not isinstance(owner, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", owner):
        raise ValueError("Use an authenticated app owner.")
    _uuid(request_id)
    discount = _discount(discount_percent)
    # Validate all fields before recording any work.
    first = request_message(request_id, snapshot_id, 0, 0, 0, None, discount, now=bridge.now())
    key = f"catalogue-bulk:{request_id}:started"
    detail = encode({"owner": owner, "request_id": request_id, "snapshot_id": snapshot_id,
                     "discount_percent": discount})
    prior = _event(bridge, key)
    if prior is not None:
        if prior != detail:
            raise ValueError("Bulk request ID was reused for different details.")
        return {"request_id": request_id, "status": "submission_unknown"}
    bridge.activity.record(event_key=key, kind="catalogue.bulk", status="started", severity="info",
                           title="FEED check started", summary="Checking the saved FEED snapshot.",
                           detail=detail, action_url=f"/research?catalogue={request_id}")
    _send(bridge, first)
    return {"request_id": request_id, "status": "queued"}


def _send(bridge, request):
    prefix = f"catalogue-bulk:{request['parent_id']}:{request['step']}"
    body = encode(request)
    bridge.activity.record(event_key=prefix + ":request", kind="catalogue.bulk_page", status="started",
                           severity="info", title="FEED check page", summary="Checking one bounded page.",
                           detail=body, action_url="/research")
    bridge.client.send_message(QueueUrl=bridge.request_url, MessageBody=body)


def status(bridge, *, owner, request_id, after=-1, limit=20):
    _uuid(request_id)
    if type(after) is not int or after < -1 or type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("Invalid results page.")
    started = _event(bridge, f"catalogue-bulk:{request_id}:started")
    if started is None or json.loads(started).get("owner") != owner:
        return None
    prefix = f"catalogue-bulk:{request_id}:"
    with bridge.engine.connect() as connection:
        cursor = 0
        if after >= 0:
            cursor = connection.execute(select(activity_events.c.id).where(
                activity_events.c.event_key == f"{prefix}{after}:result")).scalar_one_or_none()
            if cursor is None:
                raise ValueError("Invalid results cursor.")
        results = activity_events.c.event_key.like(prefix + "%:result")
        rows = connection.execute(select(activity_events.c.detail).where(
            activity_events.c.kind == "catalogue.bulk_page", results, activity_events.c.id > cursor)
            .order_by(activity_events.c.id).limit(limit + 1)).scalars().all()
        total = connection.execute(select(func.count()).select_from(activity_events).where(
            activity_events.c.kind == "catalogue.bulk_page", results)).scalar_one()
        latest = connection.execute(select(activity_events.c.detail).where(
            activity_events.c.kind == "catalogue.bulk_page", activity_events.c.event_key.like(prefix + "%:request"))
            .order_by(activity_events.c.id.desc()).limit(1)).scalar_one_or_none()
    visible = [json.loads(row) for row in rows[:limit]]
    terminal = _event(bridge, prefix + "finished")
    state = ("needs_review" if _event(bridge, prefix + "conflict") is not None else
             json.loads(terminal)["status"] if terminal else "pending")
    return {"request_id": request_id, "status": state, "pages": visible,
            "next_after": visible[-1]["request"]["step"] if len(rows) > limit else None,
            "pages_completed": total, "pending_page": json.loads(latest)["step"] if latest else None}


def receive(bridge, raw, receipt):
    try:
        preview = json.loads(raw) if isinstance(raw, str) else raw
        request = preview["request"]
        parent, step = _uuid(request["parent_id"]), request["step"]
        if type(step) is not int or step < 0:
            raise ValueError
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        bridge._delete(receipt)
        return "discarded"
    prefix = f"catalogue-bulk:{parent}:"
    saved = _event(bridge, f"{prefix}{step}:request")
    if saved is None or _event(bridge, prefix + "started") is None:
        bridge._delete(receipt)
        return "discarded"
    try:
        result = parse_result(raw, expected_request=json.loads(saved), now=bridge.now())
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        _finish(bridge, parent, "needs_review", "A worker page was invalid; review before retrying.")
        bridge._delete(receipt)
        return "needs_review"
    existing_result = _event(bridge, f"{prefix}{step}:result")
    if existing_result is not None and existing_result != encode(result):
        bridge.activity.record(event_key=prefix + "conflict", kind="catalogue.bulk", status="needs_review",
                               severity="warning", title="FEED check returned conflicting results",
                               summary="The same page returned different results. Review before using them.",
                               action_url=f"/research?catalogue={parent}")
        bridge._delete(receipt)
        return "needs_review"
    if _event(bridge, prefix + "finished") is not None:
        bridge._delete(receipt)
        return "discarded"
    try:
        page = result["page"]
        incomplete = (page is None or page["status"] != "complete" or page["row"]["listed_price"] is None
                      or any(v["lowest_ask"] is None for v in page["variants"]))
        bridge.activity.record(event_key=f"{prefix}{step}:result", kind="catalogue.bulk_page",
                               status="needs_review" if incomplete else "completed", severity="warning" if incomplete else "info",
                               title="FEED check page result", summary="FEED check page received.",
                               detail=encode(result), action_url="/research")
        if page is None:
            _finish(bridge, parent, "needs_review", "The check stopped; review the PC and retry.")
        else:
            variant = page["next_variant_offset"]
            next_style = page["style_offset"] if variant is not None else page["style_offset"] + 1
            if next_style >= page["style_count"]:
                with bridge.engine.connect() as connection:
                    incomplete = connection.execute(select(func.count()).select_from(activity_events).where(
                        activity_events.c.kind == "catalogue.bulk_page",
                        activity_events.c.status == "needs_review",
                        activity_events.c.event_key.like(prefix + "%:result"))).scalar_one()
                if incomplete:
                    _finish(bridge, parent, "needs_review", f"{incomplete} pages have unavailable values; review results.")
                else:
                    _finish(bridge, parent, "completed", "FEED check completed.")
            else:
                next_request = request_message(parent, request["snapshot_id"], step + 1, next_style,
                                               variant or 0, page["variants_id"] if variant is not None else None,
                                               request["discount_percent"], now=bridge.now())
                existing = _event(bridge, f"{prefix}{step + 1}:request")
                if existing is not None:
                    previous = json.loads(existing)
                    if any(previous[key] != next_request[key] for key in
                           ("parent_id", "snapshot_id", "step", "style_offset", "variant_offset", "variants_id", "discount_percent")):
                        raise ValueError("Conflicting continuation.")
                    next_request = previous
                if _date(next_request["expires_at"]) <= bridge.now():
                    _finish(bridge, parent, "needs_review", "A FEED page expired; start a new check.")
                else:
                    _send(bridge, next_request)
        bridge._delete(receipt)
        return "completed"
    except Exception:
        # Leave a known message unacknowledged if database persistence or the
        # continuation send fails. Replay uses the same saved page result.
        raise


def _finish(bridge, parent, state, summary):
    bridge.activity.record(event_key=f"catalogue-bulk:{parent}:finished", kind="catalogue.bulk",
                           status=state, severity="info" if state == "completed" else "warning",
                           title="FEED check complete" if state == "completed" else "FEED check needs review",
                           summary=summary, detail=encode({"status": state}), action_url=f"/research?catalogue={parent}")


def sweep(bridge, *, limit=100):
    """Retry an outstanding saved page with its identical body, or stop on expiry."""
    if not hasattr(bridge, "_bulk_sweep_after"):
        bridge._bulk_sweep_after = 0
        bridge._bulk_last_send = {}
    with bridge.engine.connect() as connection:
        parents = connection.execute(select(activity_events.c.id, activity_events.c.event_key).where(
            activity_events.c.kind == "catalogue.bulk", activity_events.c.status == "started",
            activity_events.c.id > bridge._bulk_sweep_after).order_by(activity_events.c.id).limit(limit)).all()
    bridge._bulk_sweep_after = parents[-1][0] if len(parents) == limit else 0
    now = _now(bridge.now())
    for _, key in parents:
        if not key.startswith("catalogue-bulk:") or not key.endswith(":started"):
            continue
        parent = key[len("catalogue-bulk:"):-len(":started")]
        prefix = f"catalogue-bulk:{parent}:"
        if _event(bridge, prefix + "finished") is not None:
            bridge._bulk_last_send.pop(parent, None)
            continue
        with bridge.engine.connect() as connection:
            latest = connection.execute(select(activity_events.c.detail).where(
                activity_events.c.kind == "catalogue.bulk_page",
                activity_events.c.event_key.like(prefix + "%:request"))
                .order_by(activity_events.c.id.desc()).limit(1)).scalar_one_or_none()
        if latest is None:
            _finish(bridge, parent, "needs_review", "No page was saved; start a new check.")
            continue
        request = json.loads(latest)
        if _event(bridge, f"{prefix}{request['step']}:result") is not None:
            # The result delivery remains unacknowledged until continuation
            # succeeds, so the queue itself drives that recovery.
            continue
        if _date(request["expires_at"]) <= now:
            _finish(bridge, parent, "needs_review", "A FEED page expired; start a new check.")
            continue
        if (now - _date(request["created_at"])).total_seconds() < 30:
            continue
        last = bridge._bulk_last_send.get(parent)
        if last is None or (now - last).total_seconds() >= 30:
            bridge.client.send_message(QueueUrl=bridge.request_url, MessageBody=latest)
            bridge._bulk_last_send[parent] = now
