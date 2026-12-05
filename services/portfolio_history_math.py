"""
services/portfolio_history_math.py
Pure functions for the daily portfolio-value history (no Firestore, no
network), so the rules are unit-tested in tests/test_portfolio_history.py.

Total value uses the same formula as PortfolioService.get_overview:
  available_cash + Σ manual shares×price + Σ strategies(cash_in_strategy + Σ shares×price)
Net deposits = total_deposited − total_withdrawn (what the user put in).
"""
from collections import defaultdict
from datetime import date, timedelta

RANGES = ("1W", "1M", "3M", "YTD", "1Y", "5Y", "ALL")
WEEKLY_RANGES = ("5Y", "ALL")   # thinned to one point per week


def _r2(n) -> float:
    return round(float(n or 0), 2)


def uid_from_path(path: str, collection: str) -> str | None:
    """users/{uid}/{collection}/{doc} -> uid (None for any other shape)."""
    parts = path.split("/")
    if len(parts) == 4 and parts[0] == "users" and parts[2] == collection:
        return parts[1]
    return None


def position_value(pos: dict, prices: dict) -> float:
    """Shares × today's price; falls back to the stored value if no price."""
    p = prices.get(pos.get("symbol"))
    if p and p > 0:
        return float(pos.get("shares", 0)) * p
    return float(pos.get("current_value", 0) or 0)


def compute_totals(summaries: dict, manual: dict, strategies: dict,
                   strat_positions: dict, prices: dict) -> dict:
    """
    summaries:       {uid: summary doc}
    manual:          {uid: [manual position docs]}
    strategies:      {uid: {strategy_key: allocation doc}}
    strat_positions: {uid: [strategy position docs]}
    -> {uid: {"value": total, "deposits": net deposits}}
    """
    out = {}
    for uid, s in summaries.items():
        cash = float(s.get("available_cash", 0) or 0)
        manual_val = sum(position_value(p, prices) for p in manual.get(uid, []))
        by_key = defaultdict(float)
        for p in strat_positions.get(uid, []):
            by_key[p.get("strategy_key")] += position_value(p, prices)
        strat_val = sum(float(a.get("cash_in_strategy", 0) or 0) + by_key.get(k, 0.0)
                        for k, a in strategies.get(uid, {}).items())
        deposits = float(s.get("total_deposited", 0) or 0) - float(s.get("total_withdrawn", 0) or 0)
        out[uid] = {"value": _r2(cash + manual_val + strat_val), "deposits": _r2(deposits)}
    return out


def range_start(range_key: str, today: date) -> date | None:
    """First day shown for a range (None = everything)."""
    if range_key == "1W": return today - timedelta(days=7)
    if range_key == "1M": return today - timedelta(days=31)
    if range_key == "3M": return today - timedelta(days=92)
    if range_key == "YTD": return date(today.year, 1, 1)
    if range_key == "1Y": return today - timedelta(days=366)
    if range_key == "5Y": return today - timedelta(days=5 * 366)
    return None


def years_needed(range_key: str, today: date) -> list[int] | None:
    """Which yearly docs to read (None = read them all)."""
    start = range_start(range_key, today)
    return None if start is None else list(range(start.year, today.year + 1))


def weekly(points: list[dict]) -> list[dict]:
    """Keep the last point of each ISO week (and always the very last point)."""
    if not points:
        return points
    by_week = {}
    for p in points:
        y, w, _ = date.fromisoformat(p["date"]).isocalendar()
        by_week[(y, w)] = p
    thinned = list(by_week.values())
    if thinned[-1] is not points[-1]:
        thinned.append(points[-1])
    return thinned


def select_points(year_docs: list[dict], range_key: str, today: date) -> list[dict]:
    """Merge yearly docs into [{date, value, deposits}] for the range, oldest first."""
    merged = {}
    for doc in year_docs:
        for d, v in (doc.get("points") or {}).items():
            merged[d] = v
    start = range_start(range_key, today)
    pts = [{"date": d, "value": v.get("v"), "deposits": v.get("d")}
           for d, v in sorted(merged.items())
           if start is None or date.fromisoformat(d) >= start]
    return weekly(pts) if range_key in WEEKLY_RANGES else pts
