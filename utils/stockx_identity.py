"""Existing exact StockX style matching, without credentials or HTTP imports."""

import re


def normalize_market_style_member(value) -> str:
    """Normalize harmless style-code separators without allowing fuzzy matches."""
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def split_market_style_codes(value) -> tuple[str, ...]:
    """Return normalized members of a slash-delimited StockX style value."""
    return tuple(normalized for part in str(value or "").split("/")
                 if (normalized := normalize_market_style_member(part)))


def market_style_codes_match(requested, returned) -> bool:
    """Validate a query against StockX's single or combined returned style."""
    requested_codes = set(split_market_style_codes(requested))
    returned_codes = set(split_market_style_codes(returned))
    if not requested_codes or not returned_codes:
        return False
    # A single style can be one member of a combined StockX style. Combined
    # queries must match the full set, not only one related style.
    if len(requested_codes) == 1:
        return requested_codes.issubset(returned_codes)
    return requested_codes == returned_codes
