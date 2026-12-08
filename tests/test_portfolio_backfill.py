"""
tests/test_portfolio_backfill.py — rebuilding past daily values from trades.
Run: pytest tests/test_portfolio_backfill.py
"""
import os
import sys
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from services.portfolio_backfill import (  # noqa: E402
    price_on, replay_values, trade_day, yahoo_closes, yahoo_range_for,
)

D1, D2, D3 = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)


def test_trade_day_uses_eastern_time():
    # 02:00 UTC on Dec 3 is still Dec 2 in New York
    assert trade_day("2026-12-03T02:00:00+00:00") == D2
    assert trade_day(datetime(2026, 12, 3, 15, tzinfo=timezone.utc)) == D3
    assert trade_day(None) is None and trade_day("junk") is None


def test_price_on_falls_back_to_earlier_close_then_trade_price():
    closes = {D1: 10.0}
    assert price_on(closes, D2) == 10.0
    assert price_on({}, D2, 7.0) == 7.0


def test_replay_undoes_trades_after_each_day():
    # $10k deposited. Dec 2 bought 10 GOOGL @ 100 ($1000). Dec 3 sold 5 @ 110 ($550).
    # Now: 5 shares, cash 10000 - 1000 + 550 = 9550.
    trades = [
        {"symbol": "GOOGL", "action": "BUY", "shares": 10, "price": 100, "total": 1000,
         "timestamp": "2026-12-02T15:00:00+00:00"},
        {"symbol": "GOOGL", "action": "SELL", "shares": 5, "price": 110, "total": 550,
         "timestamp": "2026-12-03T15:00:00+00:00"},
    ]
    closes = {"GOOGL": {D1: 95.0, D2: 105.0, D3: 112.0}}
    out = replay_values(cash_now=9550, shares_now={"GOOGL": 5}, trades=trades,
                        days=[D1, D2, D3], closes=closes, deposits=10000)
    assert out["2026-12-01"] == {"v": 10000.0, "d": 10000.0}          # all cash
    assert out["2026-12-02"]["v"] == 9000 + 10 * 105                     # 10050
    assert out["2026-12-03"]["v"] == 9550 + 5 * 112                      # 10110


def test_yahoo_closes_and_range():
    chart = {"timestamp": [int(datetime(2026, 12, 1, 21, tzinfo=timezone.utc).timestamp())],
             "indicators": {"quote": [{"close": [123.4]}]}}
    assert yahoo_closes(chart) == {D1: 123.4}
    assert yahoo_closes(None) == {}
    assert yahoo_range_for(date(2026, 11, 20), D3) == "1mo"
    assert yahoo_range_for(date(2025, 1, 1), D3) == "2y"
