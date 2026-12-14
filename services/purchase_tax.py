"""Reviewed Ontario purchase-tax defaults, never a substitute for a receipt."""
from decimal import Decimal, ROUND_HALF_UP
import re


CHILD = re.compile(r"\b(?:kids?|children(?:'s)?|youth|boys?|girls?|infants?|toddlers?|junior|gs|ps|td)\b", re.I)
SPECIALIST = re.compile(r"\b(?:cleats?|soccer|skates?|inline|ski|bowling|flippers?|wetsuits?|costumes?|football boots?|firm ground|artificial grass|fg|ag|sg|mg)\b", re.I)


def suggested_tax(item_type, size, size_system="", product_name=""):
    """Apply the user's Ontario size defaults only with explicit child evidence."""
    size = size.strip().upper()
    system = size_system.strip().upper()
    if SPECIALIST.search(product_name):
        return 13, "Specialist sports/costume items: verify the receipt; 13% suggested."
    if item_type == "Footwear":
        youth = re.fullmatch(r"([0-9]+(?:\.[05])?)\s*Y", size)
        child = re.fullmatch(r"([0-9]+(?:\.[05])?)\s*C", size)
        child_title = re.search(r"\((?:GS|PS|TD|KIDS|YOUTH|BOYS|GIRLS)\)|\b(?:GRADE SCHOOL|BIG KIDS)\b", product_name, re.I)
        explicit_youth_system = system in {"US Y", "US YOUTH", "US GS", "US KIDS", "US CHILDREN"} or (
            child_title and system in {"", "US", "US M", "US MEN"}
        )
        if not youth and explicit_youth_system:
            youth = re.fullmatch(r"([0-9]+(?:\.[05])?)", size)
        if youth and Decimal("0") < Decimal(youth[1]) <= Decimal("6"):
            return 5, "Youth footwear through 6Y: 5% GST suggested."
        if child and Decimal("0") < Decimal(child[1]) <= Decimal("13.5"):
            return 5, "Child/toddler US footwear: 5% GST suggested."
    if item_type == "Apparel" and (
        CHILD.search(product_name) or CHILD.search(size_system)
        or re.fullmatch(r"(?:[0-9]+(?:-[0-9]+)?\s*[MT]|[0-9]+\s*Y|Y(?:XS|S|M|L|XL|XXL))", size)
    ):
        return 5, "Children's apparel: 5% GST suggested; confirm receipt eligibility."
    return 13, "Ontario default: 13% HST. Unlabelled sizes are not assumed to be youth."


def tax_total(subtotal: Decimal, rate: int):
    tax = (subtotal * Decimal(rate) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return tax, subtotal + tax
