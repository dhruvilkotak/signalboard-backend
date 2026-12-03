"""
tests/test_quote_router.py — quote endpoints with Yahoo mocked out.
Run: pytest tests/test_quote_router.py
"""
import os
import sys
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from routers import quote  # noqa: E402

RESULT = {
    "meta": {"symbol": "AAPL", "regularMarketPrice": 200.0, "previousClose": 190.0,
             "chartPreviousClose": 190.0, "dataGranularity": "5m"},
    "timestamp": [1764772200],
    "indicators": {"quote": [{"open": [194.0], "close": [195.0]}]},
}


@pytest.fixture
def client():
    for cache in [quote._quotes, *quote._history.values()]:
        cache.clear()
    app = FastAPI()
    app.include_router(quote.router, prefix="/api/quote")
    return TestClient(app)


def test_single_quote(client):
    with patch.object(quote, "fetch_chart", new=AsyncMock(return_value=RESULT)) as m:
        r = client.get("/api/quote/aapl")
    assert r.status_code == 200 and r.json()["price"] == 200.0
    m.assert_awaited_once_with("AAPL", "5m", "1d", prepost=True)


def test_quote_is_cached(client):
    with patch.object(quote, "fetch_chart", new=AsyncMock(return_value=RESULT)) as m:
        client.get("/api/quote/AAPL")
        client.get("/api/quote/AAPL")
    assert m.await_count == 1


def test_quote_404(client):
    with patch.object(quote, "fetch_chart", new=AsyncMock(return_value=None)):
        assert client.get("/api/quote/NOPE").status_code == 404


def test_batch_skips_failures_and_dedupes(client):
    async def fake(sym, *a, **k):
        return RESULT if sym != "BAD" else None
    with patch.object(quote, "fetch_chart", new=AsyncMock(side_effect=fake)) as m:
        r = client.get("/api/quote/batch/AAPL,aapl,BAD")
    assert set(r.json()) == {"AAPL"} and m.await_count == 2


def test_batch_limit(client):
    syms = ",".join(f"S{i}" for i in range(31))
    assert client.get(f"/api/quote/batch/{syms}").status_code == 400


def test_history_ranges(client):
    with patch.object(quote, "fetch_chart", new=AsyncMock(return_value=RESULT)) as m:
        r = client.get("/api/quote/AAPL/history?range=1y")
    assert r.status_code == 200 and r.json()["range"] == "1Y"
    m.assert_awaited_once_with("AAPL", "1d", "1y", False)


def test_history_bad_range(client):
    assert client.get("/api/quote/AAPL/history?range=10Y").status_code == 400
