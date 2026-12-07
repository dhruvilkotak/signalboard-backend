"""
services/price_history.py
Price history for the stock page's simple line chart (pure; no network).
Each range maps to a Yahoo v8 chart request; parse_history turns the raw
result into [{t, p}] points plus the baseline the change is measured from
(previous close for 1D, the first point for longer ranges).
"""

# range -> (Yahoo interval, Yahoo range, cache seconds)
RANGES = {
    "1D": ("5m", "1d", 60),
    "1W": ("30m", "5d", 300),
    "1M": ("1h", "1mo", 900),
    "3M": ("1d", "3mo", 3600),
    "YTD": ("1d", "ytd", 3600),
    "1Y": ("1d", "1y", 3600),
    "5Y": ("1wk", "5y", 21600),
}


def parse_history(symbol: str, range_: str, result: dict) -> dict:
    meta = result.get("meta") or {}
    stamps = result.get("timestamp") or []
    quote = ((result.get("indicators") or {}).get("quote") or [{}])[0]
    closes = quote.get("close") or []
    points = [
        {"t": int(t), "p": round(float(c), 4)}
        for t, c in zip(stamps, closes)
        if c is not None
    ]
    if range_ == "1D":
        base = meta.get("previousClose") or meta.get("chartPreviousClose")
    else:
        base = points[0]["p"] if points else None
    return {
        "symbol": symbol,
        "range": range_,
        "base": round(float(base), 4) if base is not None else None,
        "points": points,
    }
