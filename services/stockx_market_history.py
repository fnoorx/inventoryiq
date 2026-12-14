"""Product-wide and size-specific sales summaries, independent of credentials.

An injected, read-only source must supply verified marketplace sales as
MarketSnapshot, rather than guessed website/API fields. The caller configures
the live source. StockX's sellFasterAmount is not an average sale price.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP, localcontext
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from utils.size_normalization import normalize_size


class MarketHistoryError(ValueError):
    """The source or requested identity cannot support a reliable summary."""


@dataclass(frozen=True)
class MarketSale:
    sale_id: str | None
    product_id: str
    variant_id: str
    sold_at: datetime
    price: Decimal
    currency: str
    size: str | None = None


@dataclass(frozen=True)
class MarketSummary:
    sales_count: int | None
    average_sale_price: Decimal | None


@dataclass(frozen=True)
class MarketSnapshot:
    product_id: str
    currency: str
    window_start: datetime
    window_end: datetime  # Exclusive; complete refers to precisely this window.
    fetched_at: datetime
    complete: bool
    sales: tuple[MarketSale, ...]
    variant_id: str | None = None
    size: str | None = None
    image_url: str | None = None  # Observed URL, never derived from a slug.
    viewer_context: str | None = None  # Must be explicitly verified by the source.
    summary: MarketSummary | None = None


def get_product_market_data(product_id, size=None, *, timezone, source=None, currency="CAD"):
    """Summarize all sizes, or route an explicitly supplied size to its helper.

    source(product_id=..., size=..., currency=..., viewer_context="SELLER") returns MarketSnapshot or
    None when unavailable. It must finish pagination before claiming complete
    coverage, resolve sizes uniquely, and preserve actual marketplace sale IDs.
    This module never imports the bot, reads credentials, or makes HTTP calls.
    """
    if size is not None:
        return get_size_market_data(product_id, size, timezone=timezone, source=source, currency=currency)
    return _get_market_data(product_id, None, timezone, source, currency)


def get_size_market_data(product_id, size, *, timezone, source=None, currency="CAD"):
    """Summarize only the requested size; never fall back to all-size data.

    Sizes are compared without conversions; W/Y and explicit systems remain
    distinct. A source must reject ambiguous variants instead of picking one.
    """
    if not isinstance(size, str) or not normalize_size(size):
        raise MarketHistoryError("A nonblank size is required for a size-specific lookup.")
    return _get_market_data(product_id, size.strip(), timezone, source, currency)


def _get_market_data(product_id, size, timezone, source, currency):
    product_id = _identifier(product_id)
    if not isinstance(currency, str) or currency != "CAD":
        raise MarketHistoryError("Only CAD market summaries are supported.")
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        raise MarketHistoryError("An explicit valid reporting time zone is required.") from None
    report = {
        "scope": "size" if size is not None else "product",
        "product_id": product_id, "variant_id": None, "size": size,
        "currency": currency, "timezone": timezone, "image_url": None,
        "viewer_context": "SELLER",
        "status": "unavailable", "message": "No verified marketplace sales-history source is configured.",
        "window_start": None, "window_end": None, "fetched_at": None,
        "sales_count": None, "average_sale_price": None,
        "observed_sales_count": None, "observed_average_sale_price": None,
        "sales": [], "monthly_sales": [], "last_90_days": None, "stockx_summary": None,
    }
    if source is None:
        return report
    try:
        snapshot = source(product_id=product_id, size=size, currency=currency, viewer_context="SELLER")
    except Exception:
        raise MarketHistoryError("The marketplace sales-history source could not be read.") from None
    if snapshot is None:
        report["message"] = "Marketplace sales history is unavailable for this lookup."
        return report
    sales = _validate_snapshot(snapshot, product_id, size, currency)
    report.update(
        status="available" if snapshot.complete else "partial",
        message="Sales cover the stated window." if snapshot.complete else "Observed sales only; history coverage is incomplete.",
        variant_id=snapshot.variant_id, image_url=_image_url(snapshot.image_url),
        window_start=snapshot.window_start.isoformat(), window_end=snapshot.window_end.isoformat(),
        fetched_at=snapshot.fetched_at.isoformat(),
        observed_sales_count=len(sales), observed_average_sale_price=_average(sales),
        sales=[{"sale_id": sale.sale_id, "variant_id": sale.variant_id,
                "sold_at": sale.sold_at.isoformat(), "price": sale.price, "currency": sale.currency, "size": sale.size}
               for sale in sorted(sales, key=lambda sale: (sale.sold_at, sale.sale_id or ""), reverse=True)],
    )
    recent_start = snapshot.fetched_at - timedelta(days=90)
    recent_sales = [sale for sale in sales if recent_start <= sale.sold_at < snapshot.fetched_at]
    recent_complete = (snapshot.complete and snapshot.window_start <= recent_start
                       and snapshot.window_end == snapshot.fetched_at)
    report["last_90_days"] = {
        "window_start": recent_start.isoformat(), "window_end": snapshot.fetched_at.isoformat(),
        "complete": recent_complete,
        "sales_count": len(recent_sales) if recent_complete else None,
        "average_sale_price": _average(recent_sales) if recent_complete else None,
        "observed_sales_count": len(recent_sales),
        "observed_average_sale_price": _average(recent_sales),
    }
    if snapshot.summary is not None:
        summary = snapshot.summary
        if (not isinstance(summary, MarketSummary)
                or summary.sales_count is not None and (type(summary.sales_count) is not int or summary.sales_count < 0)
                or summary.average_sale_price is not None and not _positive_money(summary.average_sale_price)):
            raise MarketHistoryError("StockX returned an invalid seller summary.")
        report["stockx_summary"] = {"sales_count": summary.sales_count, "average_sale_price": summary.average_sale_price,
                                    "period": "StockX reporting window (not specified)"}
    if snapshot.complete:
        report.update(sales_count=len(sales), average_sale_price=_average(sales))
    month = snapshot.window_start.astimezone(zone).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    while month < snapshot.window_end:
        next_month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
        monthly = [sale for sale in sales if month <= sale.sold_at < next_month]
        complete = snapshot.complete and snapshot.window_start <= month and next_month <= snapshot.window_end
        report["monthly_sales"].append({
            "month": month.strftime("%Y-%m"), "complete": complete,
            "sales_count": len(monthly) if complete else None,
            "average_sale_price": _average(monthly) if complete else None,
            "observed_sales_count": len(monthly), "observed_average_sale_price": _average(monthly),
        })
        month = next_month
    return report


def _validate_snapshot(snapshot, product_id, size, currency):
    if not isinstance(snapshot, MarketSnapshot):
        raise MarketHistoryError("The source returned an unsupported market snapshot.")
    if snapshot.viewer_context != "SELLER":
        raise MarketHistoryError("Market history must explicitly use Seller View.")
    if _identifier(snapshot.product_id) != product_id or snapshot.currency != currency:
        raise MarketHistoryError("The source returned a different product or currency.")
    if size is None:
        if snapshot.variant_id is not None or snapshot.size is not None:
            raise MarketHistoryError("A size-specific snapshot cannot represent the whole product.")
    elif (not isinstance(snapshot.size, str) or normalize_size(snapshot.size) != normalize_size(size)
          or not snapshot.variant_id):
        raise MarketHistoryError("The source did not resolve the requested size uniquely.")
    if snapshot.variant_id is not None:
        _identifier(snapshot.variant_id)
    if not all(_aware(value) for value in (snapshot.window_start, snapshot.window_end, snapshot.fetched_at)):
        raise MarketHistoryError("History timestamps must include a time zone.")
    if snapshot.window_start >= snapshot.window_end or snapshot.window_end > snapshot.fetched_at:
        raise MarketHistoryError("The history window is invalid or extends beyond its fetch time.")
    if not isinstance(snapshot.complete, bool) or not isinstance(snapshot.sales, tuple):
        raise MarketHistoryError("History requires explicit coverage and sale records.")
    # Bound a bad source before building calendar-month buckets.
    if (snapshot.window_end - snapshot.window_start).days > 366 * 10:
        raise MarketHistoryError("History windows must be no longer than ten years.")
    unique = {}
    anonymous = []
    for sale in snapshot.sales:
        if not isinstance(sale, MarketSale):
            raise MarketHistoryError("The source returned an invalid sale.")
        if sale.sale_id is None and snapshot.complete:
            raise MarketHistoryError("Complete history requires stable source sale IDs.")
        if sale.sale_id is not None and (not isinstance(sale.sale_id, str) or not sale.sale_id.strip()):
            raise MarketHistoryError("Each sale requires a stable source sale ID.")
        if _identifier(sale.product_id) != product_id or sale.currency != currency:
            raise MarketHistoryError("A sale belongs to a different product or currency.")
        variant_id = _identifier(sale.variant_id)
        if snapshot.variant_id is not None and variant_id != _identifier(snapshot.variant_id):
            raise MarketHistoryError("Size-specific history contains a different variant.")
        if not _aware(sale.sold_at) or not snapshot.window_start <= sale.sold_at < snapshot.window_end:
            raise MarketHistoryError("A sale has an unknown time zone or falls outside the history window.")
        if not _positive_money(sale.price):
            raise MarketHistoryError("Each sale requires a positive, exact Decimal price.")
        if sale.size is not None and (not isinstance(sale.size, str) or len(sale.size) > 80):
            raise MarketHistoryError("The source returned an invalid sale size.")
        if sale.sale_id is None:
            # The website returns no IDs/cursors. Preserve every row in its one
            # response; do not invent IDs or collapse equal-time/equal-price sales.
            anonymous.append(sale)
            continue
        previous = unique.get(sale.sale_id)
        if previous is not None and previous != sale:
            raise MarketHistoryError("Repeated sale IDs contain conflicting details.")
        unique[sale.sale_id] = sale
    return (*unique.values(), *anonymous)


def _positive_money(value):
    return isinstance(value, Decimal) and value.is_finite() and value > 0 and value.as_tuple().exponent >= -2


def _identifier(value):
    try:
        if not isinstance(value, str):
            raise ValueError
        return str(UUID(value))
    except ValueError:
        raise MarketHistoryError("A valid StockX product/variant ID is required.") from None


def _aware(value):
    return isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None


def _average(sales):
    if not sales:
        return None
    with localcontext() as context:
        context.prec = max(28, max(len(sale.price.as_tuple().digits) for sale in sales) + len(str(len(sales))) + 4)
        return (sum((sale.price for sale in sales), Decimal("0")) / len(sales)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _image_url(value):
    if value is None:
        return None
    try:
        if not isinstance(value, str) or len(value) > 2048:
            raise ValueError
        url = urlsplit(value)
        if (url.scheme != "https" or url.hostname != "images.stockx.com" or url.username is not None
                or url.password is not None or url.port is not None or url.fragment or not url.path.startswith("/images/")):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise MarketHistoryError("The source image must be an observed StockX image URL.") from None
    return value
