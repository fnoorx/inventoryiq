"""Size string normalization without loading Sheets, database, or credentials."""

import re


def normalize_size(value) -> str:
    text = "" if value is None else str(value).strip().upper()
    if not text:
        return ""
    text = text.replace("US ", "")
    text = text.replace("MEN'S", "MENS")
    text = re.sub(r"^MENS\s+", "", text)
    women_size = re.fullmatch(r"W\s*(\d+(?:\.\d+)?)", text)
    if women_size:
        return trim_decimal_zero(women_size.group(1)) + "W"
    men_size = re.fullmatch(r"M\s*(\d+(?:\.\d+)?)", text)
    if men_size:
        return trim_decimal_zero(men_size.group(1))
    compact = re.sub(r"\s+", "", text)
    return trim_decimal_zero(compact)


def trim_decimal_zero(value: str) -> str:
    return re.sub(r"\.0($|[A-Z]+$)", r"\1", value)
