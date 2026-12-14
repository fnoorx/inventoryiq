"""Pricing helpers.

The actual discount/tax assumptions live in pricing_private.py, which is
gitignored. This file keeps the public logic visible without exposing rates.
"""

try:
    from .pricing_private import DISCOUNT_RATE, TAX_RATE
except ImportError:
    # Public fallback for fresh clones. Create pricing_private.py locally to
    # use your real discount/tax assumptions.
    DISCOUNT_RATE = 1.0
    TAX_RATE = 1.0


def calculate_real_price(price):
    """Apply local discount/tax assumptions to estimate checkout cost."""

    if price is None:
        return None
    return round((price * DISCOUNT_RATE) * TAX_RATE, 2)
