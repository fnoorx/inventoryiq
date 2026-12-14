"""Pure, bounded CAD planning over already available LAUNCH candidate rows."""

from decimal import Decimal, InvalidOperation
import re


MAX_BUDGET = Decimal("100000.00")
MAX_CANDIDATES = 200
MAX_FRONTIER = 20000
_AMOUNT = re.compile(r"\d+(?:\.\d{1,2})?\Z")


def budget_amount(value):
    """A blank budget means ROI; supplied budgets must be exact positive CAD."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError("Enter a CAD budget with at most two decimal places.")
    raw = str(value).strip()
    if not _AMOUNT.fullmatch(raw):
        raise ValueError("Enter a CAD budget with at most two decimal places.")
    amount = Decimal(raw)
    if amount <= 0 or amount > MAX_BUDGET:
        raise ValueError("Budget must be greater than CAD 0 and at most CAD 100,000.")
    return amount


def _money(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        value = Decimal(str(value))
        return value if value.is_finite() and value > 0 and value == value.quantize(Decimal("0.01")) else None
    except (InvalidOperation, ValueError):
        return None


def _identity(row):
    if isinstance(row.get("product_id"), str) and row["product_id"].strip():
        return ("product", row["product_id"].strip())
    styles = row.get("style_codes")
    if isinstance(styles, list) and styles and all(isinstance(code, str) and code.strip() for code in styles):
        return ("style", tuple(sorted(code.strip().upper() for code in styles)))
    if isinstance(row.get("url"), str) and row["url"].strip():
        return ("url", row["url"])
    return None


def rank_launch_result(result, budget=None):
    """Choose one best size per product and maximize profit within a budget.

    No provider is called. Unknown costs/profits/identity are excluded and
    reported. Sparse exact knapsack has explicit size/work limits; a limit
    never returns a guessed or partially optimized recommendation.
    """
    budget = budget_amount(budget)
    base = {"source": "launch", "ranking_mode": "budget" if budget is not None else "roi",
            "budget_cad": format(budget, ".2f") if budget is not None else None}
    if result.get("profitability_available") is False or "candidates" not in result:
        return {**base, "status": "unavailable", "profitability_available": False,
                "candidates": [], "items": result.get("items", []),
                "total_checkout_price_cad": None, "total_profit_cad": None,
                "message": "This saved scan has source products only. Profitability and budget ranking are unavailable."}
    rows = result["candidates"]
    if len(rows) > MAX_CANDIDATES:
        raise ValueError("This scan has too many candidates to rank safely (maximum 200).")
    best = {}
    excluded = result.get("excluded_count", 0)
    for row in rows:
        cost, profit = _money(row.get("checkout_price_cad")), _money(row.get("profit_cad"))
        identity = _identity(row)
        if cost is None or profit is None or identity is None:
            excluded += 1
            continue
        item = (row, cost, profit)
        if identity not in best or profit > best[identity][2]:
            best[identity] = item
    items = list(best.values())
    if budget is None:
        selected = sorted(items, key=lambda item: item[2] / item[1], reverse=True)
    else:
        capacity = int(budget * 100)
        # cost -> (profit in cents, selected item indexes); prune dominated
        # states after each product, retaining deterministic first-seen ties.
        states = {0: (0, ())}
        for index, (_, cost, profit) in enumerate(items):
            cost_cents, profit_cents = int(cost * 100), int(profit * 100)
            updated = dict(states)
            for previous, (total, indexes) in states.items():
                next_cost = previous + cost_cents
                if next_cost <= capacity and total + profit_cents > updated.get(next_cost, (-1, ()))[0]:
                    updated[next_cost] = (total + profit_cents, (*indexes, index))
            states, greatest = {}, -1
            for cost_cents, state in sorted(updated.items()):
                if state[0] > greatest:
                    states[cost_cents] = state
                    greatest = state[0]
            if len(states) > MAX_FRONTIER:
                raise ValueError("This combination is too large to rank safely. Try a smaller budget.")
        indexes = max(states.values(), key=lambda state: state[0])[1]
        selected = [items[index] for index in indexes]
    candidates = []
    for row, cost, profit in selected:
        candidates.append({**row, "checkout_price_cad": format(cost, ".2f"),
                           "profit_cad": format(profit, ".2f"),
                           "roi": format((profit / cost).quantize(Decimal("0.0001")).normalize(), "f")})
    total_cost = sum((item[1] for item in selected), Decimal("0"))
    total_profit = sum((item[2] for item in selected), Decimal("0"))
    return {**base, "status": "ready", "profitability_available": True,
            "candidates": candidates, "candidate_count": len(items), "excluded_count": excluded,
            "total_checkout_price_cad": format(total_cost, ".2f"),
            # Retain the existing presenter key for older clients.
            "total_listed_price_cad": format(total_cost, ".2f"),
            "total_profit_cad": format(total_profit, ".2f"),
            "message": "No eligible products fit this budget." if budget is not None and not candidates else None}
