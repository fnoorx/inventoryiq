"""Project a reviewed direct sale onto the existing Sales Sheet columns.

This is a pure mapping. A later sale writer must save its own durable sale and
the unit's pending Sheet fields atomically before using the existing ID-based
Sheet retry path. No Sheet, provider or database is accessed here.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from mobile_app.direct_sale_preview import DirectSalePreview


TORONTO = ZoneInfo("America/Toronto")


def direct_sale_sheet_fields(preview: DirectSalePreview) -> dict[str, object]:
    """Use the same sale fields as StockX, with net received as Payout."""

    if not isinstance(preview, DirectSalePreview) or not preview.ready_for_confirmation or preview.holds:
        raise ValueError("A clear direct-sale review is required before Sheet projection.")
    if preview.channel != "direct" or preview.currency != "CAD" or preview.sold_at is None:
        raise ValueError("A dated CAD direct-sale review is required.")
    sold_at = datetime.fromisoformat(preview.sold_at)
    if sold_at.tzinfo is None or sold_at.utcoffset() is None:
        raise ValueError("The sale time must include its time zone.")
    if preview.item_price is None:
        raise ValueError("A reviewed item price is required.")
    if preview.net_received is None:
        raise ValueError("Net received is required before mirroring a direct sale to Sheets.")
    payout = Decimal(preview.net_received)
    if not payout.is_finite() or payout != payout.quantize(Decimal("0.01")):
        raise ValueError("Net received must be an exact CAD amount.")
    return {
        "status": "Sold",
        "sale_date": sold_at.astimezone(TORONTO).strftime("%m/%d/%Y"),
        "platform": "Direct",
        "payout": payout,
    }
