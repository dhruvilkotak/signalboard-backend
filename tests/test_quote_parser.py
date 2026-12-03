"""
tests/test_quote_parser.py — quote/history parsing, no network.
Run: pytest tests/test_quote_parser.py
"""
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from services.quote_parser import (  # noqa: E402
    downsample, market_state, parse_history, parse_quote,
)

ET = ZoneInfo("America/New_York")


def et(h, m, day=3):  # Thu 2026-12-03 unless day given
    return datetime(2026, 12, day, h, m, tzinfo=ET)


def ts(h, m, day=3):
    return int(et(h, m, day).timestamp())


PERIODS = {
    "pre":     {"start": ts(4, 0),   "end": ts(9, 30)},
    "regular": {"start": ts(9, 30),  "end": ts(16, 0)},
    "post":    {"start": ts(16, 0),  "end": ts(20, 0)},
}


def chart(bars, **meta):
    """bars: [(h, m, open, close)] on 2026-12-03 ET."""
    base = {
        "symbol": "AAPL", "exchangeName": "NMS", "fullExchangeName": "NasdaqGS",
        "instrumentType": "EQUITY", "longName": "Apple Inc.",
        "regularMarketPrice": 200.0, "previousClose": 190.0, "chartPreviousClose": 190.0,
        "regularMarketDayHigh": 201.0, "regularMarketDayLow": 189.0,
        "regularMarketVolume": 1_000_000, "currentTradingPeriod": PERIODS,
        "dataGranularity": "5m",
    }
    base.update(meta)
    return {
        "meta": base,
        "timestamp": [ts(h, m) for h, m, _, _ in bars],
        "indicators": {"quote": [{
            "open":  [o for _, _, o, _ in bars],
            "close": [c for _, _, _, c in bars],
        }]},
    }


DAY = [
    (8, 0, 191.0, 192.0),      # pre
    (9, 25, 192.0, 193.0),     # pre (last)
    (9, 30, 194.0, 195.0),     # regular open
    (12, 0, 197.0, None),      # null gap, dropped
    (15, 55, 199.0, 200.0),    # regular close
    (17, 0, 200.0, 201.5),     # post
    (19, 55, 201.5, 202.25),   # post (last)
]


# ── market state ──────────────────────────────────────────────────────────────
def test_state_from_trading_periods():
    meta = {"currentTradingPeriod": PERIODS}
    assert market_state(meta, et(5, 0)) == "PRE"
    assert market_state(meta, et(10, 0)) == "REGULAR"
    assert market_state(meta, et(16, 30)) == "POST"
    assert market_state(meta, et(21, 0)) == "CLOSED"
    assert market_state(meta, et(3, 0)) == "CLOSED"


def test_state_holiday_is_closed():
    # periods point at the previous trading day; "now" is outside all of them
    assert market_state({"currentTradingPeriod": PERIODS}, et(11, 0, day=4)) == "CLOSED"


def test_state_clock_fallback():
    assert market_state({}, et(10, 0)) == "REGULAR"
    assert market_state({}, et(8, 0)) == "PRE"
    assert market_state({}, et(17, 0)) == "POST"
    assert market_state({}, et(10, 0, day=5)) == "CLOSED"  # Saturday


# ── quote ─────────────────────────────────────────────────────────────────────
def test_quote_basics():
    q = parse_quote("aapl", chart(DAY), et(10, 0))
    assert q["symbol"] == "AAPL"
    assert q["name"] == "Apple Inc."
    assert q["tv_exchange"] == "NASDAQ"
    assert q["price"] == 200.0 and q["prev_close"] == 190.0
    assert q["change_amt"] == 10.0 and q["change_pct"] == 5.26
    assert q["open"] == 194.0          # first regular bar, not the price
    assert q["high"] == 201.0 and q["low"] == 189.0


def test_quote_regular_hours_has_no_ext_price():
    q = parse_quote("AAPL", chart(DAY), et(10, 0))
    assert q["market_state"] == "REGULAR"
    assert q["ext_price"] is None


def test_quote_after_hours_price():
    q = parse_quote("AAPL", chart(DAY), et(18, 0))
    assert q["market_state"] == "POST"
    assert q["post_market"] == 202.25
    assert q["ext_price"] == 202.25


def test_quote_overnight_keeps_after_hours_price():
    q = parse_quote("AAPL", chart(DAY), et(23, 0))
    assert q["market_state"] == "CLOSED"
    assert q["ext_price"] == 202.25


def test_quote_pre_market_price():
    pre_only = [b for b in DAY if b[0] < 9 or (b[0] == 9 and b[1] < 30)]
    q = parse_quote("AAPL", chart(pre_only), et(9, 26))
    assert q["market_state"] == "PRE"
    assert q["ext_price"] == 193.0
    assert q["open"] is None  # regular session not started


def test_quote_spark_is_regular_hours_only():
    q = parse_quote("AAPL", chart(DAY), et(18, 0))
    assert q["spark"] == [195.0, 200.0]


def test_quote_nyse_exchange():
    q = parse_quote("ORCL", chart(DAY, exchangeName="NYQ"), et(10, 0))
    assert q["tv_exchange"] == "NYSE"


def test_quote_survives_empty_result():
    q = parse_quote("XYZ", {"meta": {"regularMarketPrice": 5}}, et(10, 0))
    assert q["price"] == 5 and q["open"] is None and q["spark"] == []


# ── history ───────────────────────────────────────────────────────────────────
def test_history_1d():
    h = parse_history(chart(DAY), "1D")
    assert h["range"] == "1D" and h["interval"] == "5m"
    assert h["baseline"] == 190.0
    assert len(h["points"]) == 6  # null bar dropped
    assert h["points"][0] == {"t": ts(8, 0), "c": 192.0}
    assert h["regular"] == {"start": ts(9, 30), "end": ts(16, 0)}


def test_history_uses_range_baseline():
    h = parse_history(chart(DAY, chartPreviousClose=150.0, dataGranularity="1d"), "1Y")
    assert h["baseline"] == 150.0
    assert "regular" not in h


def test_downsample():
    assert downsample([1, 2, 3], 5) == [1, 2, 3]
    out = downsample(list(range(100)), 10)
    assert len(out) == 10 and out[0] == 0 and out[-1] == 99
