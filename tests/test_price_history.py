"""
tests/test_price_history.py — /api/quote/{symbol}/history with Yahoo mocked.
Run: pytest tests/test_price_history.py
"""
import os
import sys
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from routers import quote  # noqa: E402
from services.price_history import RANGES, parse_history  # noqa: E402

RESULT = {
    "meta": {"previousClose": 190.0, "chartPreviousClose": 185.0},
    "timestamp": [1, 2, 3, 4],
    "indicators": {"quote": [{"close": [191.0, None, 193.5, 195.0]}]},
}


@pytest.fixture
def client():
    for c in quote._history.values():
        c.clear()
    app = FastAPI()
    app.include_router(quote.router, prefix="/api/quote")
    return TestClient(app)


def test_parse_drops_gaps_and_picks_baseline():
    d = parse_history("AAPL", "1D", RESULT)
    assert d["points"] == [{"t": 1, "p": 191.0}, {"t": 3, "p": 193.5}, {"t": 4, "p": 195.0}]
    assert d["base"] == 190.0                        # 1D: previous close
    assert parse_history("AAPL", "1M", RESULT)["base"] == 191.0   # longer: first point
    assert parse_history("AAPL", "1M", {"meta": {}})["points"] == []


@pytest.mark.parametrize("rng", list(RANGES))
def test_each_range_asks_yahoo_for_its_interval(client, rng):
    interval, yrange, _ = RANGES[rng]
    with patch.object(quote, "fetch_chart", new=AsyncMock(return_value=RESULT)) as m:
        r = client.get(f"/api/quote/msft/history?range={rng.lower()}")
    assert r.status_code == 200 and r.json()["range"] == rng
    m.assert_awaited_once_with("MSFT", interval, yrange)


def test_cached_per_range(client):
    with patch.object(quote, "fetch_chart", new=AsyncMock(return_value=RESULT)) as m:
        client.get("/api/quote/MSFT/history?range=1W")
        client.get("/api/quote/MSFT/history?range=1W")
        client.get("/api/quote/MSFT/history?range=1M")
    assert m.await_count == 2


def test_bad_range_and_missing_symbol(client):
    assert client.get("/api/quote/MSFT/history?range=2H").status_code == 400
    with patch.object(quote, "fetch_chart", new=AsyncMock(return_value=None)):
        assert client.get("/api/quote/NOPE/history").status_code == 404
