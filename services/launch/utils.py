"""Small shared helpers for LAUNCH modules."""


def first_present(*values):
    for value in values:
        if value is not None:
            return value
    return None


def to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def size_sort_key(size):
    try:
        return float(size)
    except (TypeError, ValueError):
        return 999
