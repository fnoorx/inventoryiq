"""Process-relative StockX order polling with saved restart spacing.

The previous loop polls every 180 minutes from its own start. InventoryIQ
keeps that interval, but a new owner waits 180 minutes from the latest durable
claim so a restart cannot launch a near-duplicate external job.
"""

from datetime import datetime, timedelta, timezone

from mobile_app.job_scheduler import JobSlot


INTERVAL = timedelta(minutes=180)


def relative_order_slot(now: datetime, last_claimed_at: datetime | None):
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Order poll clock must be timezone-aware.")
    now_utc = now.astimezone(timezone.utc)
    if last_claimed_at is None:
        due = now_utc
    else:
        if last_claimed_at.tzinfo is None or last_claimed_at.utcoffset() is None:
            raise ValueError("Last order poll must be timezone-aware.")
        due = last_claimed_at.astimezone(timezone.utc) + INTERVAL
        if now_utc < due:
            return None
    # A saved claim becomes the anchor for the next interval. If the process
    # was down past one or more slots, return only one overdue poll.
    slot_time = due.replace(microsecond=(due.microsecond // 1000) * 1000)
    return JobSlot("stockx_orders", f"stockx_orders:{slot_time.isoformat(timespec='milliseconds')}", due)
