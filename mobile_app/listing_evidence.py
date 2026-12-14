"""Validated authenticated StockX listing evidence (GET only, never activated by default).

``StockxListingEvidence`` wraps ``StockxSellingReader.listing`` with a fresh
one-request budget per read and strict validation of the reply: the exact
listing ID, a known status, CAD amount, STANDARD/FLEX inventory type and
time-zone-aware timestamps. Any failure or doubt yields an ``unknown`` state,
never ``inactive``. It exposes ``read_get`` with the same result shape as the
test ``FakeListingReader`` so the lifecycle recheck can use it later. No
factory constructs it, and callers must inject the GET and header callables.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re
from uuid import uuid4

from mobile_app.direct_sale_preview import InactiveListingVerification, ListingSnapshot
from services.stockx_selling import StockxSellingReader, parse_money

LISTING_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
# A provider clock a little ahead of ours is tolerated; more is suspicious.
MAX_CLOCK_SKEW = timedelta(minutes=5)
STATES = {"ACTIVE": "active", "INACTIVE": "inactive"}
INVENTORY_TYPES = frozenset({"STANDARD", "FLEX"})
SOURCE = "stockx_authenticated_get"


@dataclass(frozen=True)
class ListingEvidence:
    listing_id: str
    status: str
    amount: Decimal
    currency_code: str
    inventory_type: str
    created_at: str
    updated_at: str
    observed_at: str


def _aware(value, now):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing timestamp")
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None or parsed > now + MAX_CLOCK_SKEW:
        raise ValueError("invalid timestamp")
    return parsed


class StockxListingEvidence:
    def __init__(self, *, get, headers):
        if not callable(get) or not callable(headers):
            raise ValueError("Inject explicit StockX GET and header callables.")
        self._get, self._headers = get, headers
        self.requests_made = 0

    def read(self, listing_id, now) -> ListingEvidence:
        """One authenticated GET; raises ValueError for anything unverified."""
        if not isinstance(listing_id, str) or not LISTING_ID.fullmatch(listing_id):
            raise ValueError("Use an exact listing ID.")
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Use an aware read time.")
        reader = StockxSellingReader(max_requests=1, get=self._get, headers=self._headers)
        try:
            data = reader.listing(listing_id)
        except Exception:
            raise ValueError("Listing read failed.") from None
        finally:
            self.requests_made += reader.requests_made
        if reader.requests_made != 1 or not isinstance(data, dict):
            raise ValueError("Listing read was not a single verified request.")
        status = data.get("status")
        currency = data.get("currencyCode")
        kind = data.get("inventoryType")
        amount = parse_money(data.get("amount"))
        if (data.get("listingId") != listing_id or not isinstance(status, str) or status != status.strip().upper()
                or not status or currency != "CAD" or kind not in INVENTORY_TYPES
                or amount is None or amount <= 0):
            raise ValueError("Listing reply did not match the request.")
        try:
            created = _aware(data.get("createdAt"), now)
            updated = _aware(data.get("updatedAt"), now)
        except (TypeError, ValueError):
            raise ValueError("Listing reply has invalid timestamps.") from None
        if updated < created:
            raise ValueError("Listing reply has invalid timestamps.")
        return ListingEvidence(listing_id, status, amount, currency, kind, created.isoformat(),
                               updated.isoformat(), now.astimezone(timezone.utc).isoformat(timespec="milliseconds"))

    def read_get(self, inventory_id, listing_id, now):
        """Same result shape as ``FakeListingReader.read_get``; doubt is ``unknown``."""
        try:
            evidence = self.read(listing_id, now)
        except Exception:
            return ListingSnapshot(inventory_id, listing_id, "unknown", None)
        # Only an exact INACTIVE reply is proof; DELETED/CANCELED/MATCHED etc.
        # stay unknown until the lifecycle explicitly accepts them.
        state = STATES.get(evidence.status, "unknown")
        proof = (InactiveListingVerification(
            inventory_id=inventory_id, listing_id=listing_id, observed_status="INACTIVE",
            observed_at=evidence.observed_at, source=SOURCE, read_id=uuid4().hex,
        ) if state == "inactive" else None)
        return ListingSnapshot(inventory_id, listing_id, state, proof)
