"""
services/portfolio_backfill.py
Rebuild past daily account values from trade history (pure, no I/O, so it is
unit-tested in tests/test_portfolio_backfill.py).

Idea: start from what the user holds *now* and walk backwards through their
trades, undoing each one, to get what they held at the close of every past
trading day. Then value = cash + Σ shares × that day's close.

Cash here is all of the user's cash: available_cash + every strategy's
cash_in_strategy. Moving money into/out of a strategy (allocate, reduce, stop)
only shifts cash between those two places, so it doesn't change the total and
needs no replay. Only BUY/SELL trades (manual and strategy) change it:
  undo BUY  -> shares −= qty, cash += total
  undo SELL -> shares += qty, cash −= total
"""
from collections import defaultdict
from datetime import date, datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def trade_day(ts) -> date | None:
    """Trade timestamp (ISO string or datetime, UTC) -> its trading day in ET."""
    if ts is None:
        return None
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=ZoneInfo("UTC"))
    return ts.astimezone(ET).date()


def price_on(closes: dict, day: date, fallback: float | None = None) -> float | None:
    """Close on `day`, else the latest close before it, else `fallback`."""
    if day in closes:
        return closes[day]
    earlier = [d for d in closes if d < day]
    return closes[max(earlier)] if earlier else fallback


def replay_values(*, cash_now: float, shares_now: dict, trades: list[dict],
                  days: list[date], closes: dict, deposits: float) -> dict:
    """
    cash_now:   available_cash + Σ cash_in_strategy (today, after all trades)
    shares_now: {symbol: shares held now (manual + strategy)}
    trades:     [{symbol, action BUY|SELL, shares, total, price, timestamp}]
    days:       trading days to value (any order)
    closes:     {symbol: {date: close}}
    -> {"YYYY-MM-DD": {"v": value, "d": deposits}} for each day
    """
    cash = float(cash_now)
    shares = defaultdict(float, {s: float(q) for s, q in shares_now.items()})
    dated = sorted(((trade_day(t.get("timestamp")), t) for t in trades if trade_day(t.get("timestamp"))),
                   key=lambda x: x[0], reverse=True)
    last_price = {}
    for _, t in dated:                                  # fallback if Yahoo has no close
        last_price.setdefault(t.get("symbol"), float(t.get("price") or 0))

    out, i = {}, 0
    for day in sorted(days, reverse=True):
        # undo every trade made after this day's close
        while i < len(dated) and dated[i][0] > day:
            t = dated[i][1]
            sym, qty, total = t.get("symbol"), float(t.get("shares") or 0), float(t.get("total") or 0)
            if (t.get("action") or "").upper() == "BUY":
                shares[sym] -= qty
                cash += total
            elif (t.get("action") or "").upper() == "SELL":
                shares[sym] += qty
                cash -= total
            i += 1
        held = 0.0
        for sym, q in shares.items():
            if abs(q) < 1e-9:
                continue
            p = price_on(closes.get(sym, {}), day, last_price.get(sym))
            held += q * (p or 0)
        out[day.isoformat()] = {"v": round(cash + held, 2), "d": round(float(deposits), 2)}
    return out


def yahoo_closes(chart: dict | None) -> dict:
    """Yahoo v8 chart result (interval 1d) -> {date(ET): close}."""
    if not chart:
        return {}
    ts = chart.get("timestamp") or []
    q = ((chart.get("indicators") or {}).get("quote") or [{}])[0]
    closes = q.get("close") or []
    out = {}
    for t, c in zip(ts, closes):
        if c is not None:
            out[datetime.fromtimestamp(t, ET).date()] = float(c)
    return out


def yahoo_range_for(start: date, today: date) -> str:
    """Smallest Yahoo `range` that reaches back to `start`."""
    days = (today - start).days
    for limit, r in ((25, "1mo"), (85, "3mo"), (175, "6mo"), (360, "1y"), (720, "2y"), (1800, "5y")):
        if days <= limit:
            return r
    return "max"
