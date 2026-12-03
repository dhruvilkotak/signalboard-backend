"""
services/quote_parser.py
Pure functions that turn a Yahoo v8 chart result into SignalBoard's quote and
history shapes. No network, no clock reads (callers pass `now`), so every rule
here is unit-tested in tests/test_quote_parser.py.

Why intraday bars: the chart API's `meta` has no open, market state,
pre/post-market price or market cap. The 5-minute bars (with pre/post) give us
today's open, the extended-hours price and a sparkline in the same request.
"""
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
SPARK_POINTS = 48

# Yahoo exchange codes -> TradingView exchange prefix
_TV_EXCHANGE = {
    "NMS": "NASDAQ", "NGM": "NASDAQ", "NCM": "NASDAQ", "NAS": "NASDAQ",
    "NYQ": "NYSE", "NYS": "NYSE",
    "PCX": "AMEX", "ASE": "AMEX", "BTS": "CBOE", "CXI": "CBOE",
}

# Extended-hours fallback (ET) when Yahoo gives no trading periods
_PRE_START, _REG_START, _REG_END, _POST_END = (4, 0), (9, 30), (16, 0), (20, 0)


# ── bars ─────────────────────────────────────────────────────────────────────
def bars(result: dict) -> list[dict]:
    """[{t, o, c}] with null bars dropped (Yahoo pads gaps with null)."""
    ts = result.get("timestamp") or []
    q = ((result.get("indicators") or {}).get("quote") or [{}])[0]
    opens, closes = q.get("open") or [], q.get("close") or []
    out = []
    for i, t in enumerate(ts):
        c = closes[i] if i < len(closes) else None
        if c is None:
            continue
        o = opens[i] if i < len(opens) and opens[i] is not None else c
        out.append({"t": t, "o": o, "c": c})
    return out


# ── sessions ─────────────────────────────────────────────────────────────────
def _et_ts(day: datetime, hm: tuple[int, int]) -> int:
    return int(day.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0).timestamp())


def regular_window(result: dict, bar_list: list[dict]) -> tuple[int, int] | None:
    """Regular session (start, end) for the day the bars belong to."""
    periods = (result.get("meta") or {}).get("tradingPeriods")
    if isinstance(periods, dict) and periods.get("regular"):
        last = periods["regular"][-1]
        p = last[0] if isinstance(last, list) else last
        if p.get("start") and p.get("end"):
            return p["start"], p["end"]
    if not bar_list:
        return None
    day = datetime.fromtimestamp(bar_list[-1]["t"], ET)
    return _et_ts(day, _REG_START), _et_ts(day, _REG_END)


def market_state(meta: dict, now: datetime) -> str:
    """PRE | REGULAR | POST | CLOSED — from Yahoo's current trading period
    (handles holidays and half days), falling back to the ET clock."""
    now_ts = int(now.timestamp())
    ctp = meta.get("currentTradingPeriod") or {}
    if all((ctp.get(k) or {}).get("start") for k in ("pre", "regular", "post")):
        for key, state in (("pre", "PRE"), ("regular", "REGULAR"), ("post", "POST")):
            if ctp[key]["start"] <= now_ts < ctp[key]["end"]:
                return state
        return "CLOSED"
    et = now.astimezone(ET)
    if et.weekday() >= 5:
        return "CLOSED"
    hm = (et.hour, et.minute)
    if _PRE_START <= hm < _REG_START:
        return "PRE"
    if _REG_START <= hm < _REG_END:
        return "REGULAR"
    if _REG_END <= hm < _POST_END:
        return "POST"
    return "CLOSED"


def split_sessions(bar_list: list[dict], window: tuple[int, int] | None):
    """(pre, regular, post) bars."""
    if not window:
        return [], bar_list, []
    start, end = window
    pre = [b for b in bar_list if b["t"] < start]
    reg = [b for b in bar_list if start <= b["t"] < end]
    post = [b for b in bar_list if b["t"] >= end]
    return pre, reg, post


def downsample(values: list[float], n: int = SPARK_POINTS) -> list[float]:
    if len(values) <= n:
        return values
    step = (len(values) - 1) / (n - 1)
    return [values[round(i * step)] for i in range(n)]


def _r(x):
    return round(x, 2) if isinstance(x, (int, float)) else None


# ── quote ────────────────────────────────────────────────────────────────────
def parse_quote(symbol: str, result: dict, now: datetime) -> dict:
    meta = result.get("meta") or {}
    price = meta.get("regularMarketPrice") or 0
    prev_close = meta.get("previousClose") or meta.get("chartPreviousClose") or price
    change_amt = price - prev_close
    change_pct = (change_amt / prev_close * 100) if prev_close else 0

    bar_list = bars(result)
    pre, reg, post = split_sessions(bar_list, regular_window(result, bar_list))
    state = market_state(meta, now)
    pre_price = pre[-1]["c"] if pre else None
    post_price = post[-1]["c"] if post else None
    if state == "REGULAR":
        ext = None
    elif state == "PRE":
        ext = pre_price
    else:  # POST, or CLOSED overnight/weekend: last after-hours trade
        ext = post_price

    exch = meta.get("exchangeName")
    return {
        "symbol":        symbol.upper(),
        "name":          meta.get("longName") or meta.get("shortName"),
        "exchange":      meta.get("fullExchangeName") or exch,
        "tv_exchange":   _TV_EXCHANGE.get(exch),
        "type":          meta.get("instrumentType"),
        "price":         _r(price),
        "open":          _r(reg[0]["o"]) if reg else None,
        "high":          _r(meta.get("regularMarketDayHigh")),
        "low":           _r(meta.get("regularMarketDayLow")),
        "volume":        meta.get("regularMarketVolume", 0),
        "prev_close":    _r(prev_close),
        "change_pct":    round(change_pct, 2),
        "change_amt":    round(change_amt, 2),
        "mkt_cap":       None,  # not in the chart API; needs a separate source
        "currency":      meta.get("currency", "USD"),
        "market_state":  state,
        "pre_market":    _r(pre_price),
        "post_market":   _r(post_price),
        "ext_price":     _r(ext),
        "spark":         [_r(c) for c in downsample([b["c"] for b in reg])],
        "source":        "yahoo_finance",
    }


# ── history ──────────────────────────────────────────────────────────────────
def parse_history(result: dict, range_key: str) -> dict:
    meta = result.get("meta") or {}
    bar_list = bars(result)
    out = {
        "symbol":     (meta.get("symbol") or "").upper(),
        "range":      range_key,
        "interval":   meta.get("dataGranularity"),
        # close just before the range starts: the baseline for the range's change
        "baseline":   _r(meta.get("chartPreviousClose") or meta.get("previousClose")),
        "points":     [{"t": b["t"], "c": _r(b["c"])} for b in bar_list],
    }
    if range_key == "1D":
        window = regular_window(result, bar_list)
        out["regular"] = {"start": window[0], "end": window[1]} if window else None
    return out
