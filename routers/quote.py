"""
routers/quote.py
Live quotes and chart history from Yahoo Finance (server-to-server, no key).
Fetching: services/yahoo_chart.py · Parsing: services/quote_parser.py
"""
import asyncio
from datetime import datetime, timezone

from cachetools import TTLCache
from fastapi import APIRouter, HTTPException

from services.quote_parser import parse_history, parse_quote
from services.yahoo_chart import fetch_chart

router = APIRouter()

MAX_BATCH = 30

# Quotes: 30 s so polling clients share one Yahoo call
_quotes: TTLCache = TTLCache(maxsize=300, ttl=30)

# range key -> (Yahoo interval, Yahoo range, include pre/post, cache seconds)
HISTORY_RANGES = {
    "1D":  ("5m",  "1d",  True,  60),
    "1W":  ("30m", "5d",  False, 60),
    "1M":  ("60m", "1mo", False, 300),
    "3M":  ("1d",  "3mo", False, 3600),
    "YTD": ("1d",  "ytd", False, 3600),
    "1Y":  ("1d",  "1y",  False, 3600),
    "5Y":  ("1wk", "5y",  False, 3600),
}
_history: dict[str, TTLCache] = {
    key: TTLCache(maxsize=300, ttl=cfg[3]) for key, cfg in HISTORY_RANGES.items()
}


async def _quote(sym: str) -> dict | None:
    if sym in _quotes:
        return _quotes[sym]
    result = await fetch_chart(sym, "5m", "1d", prepost=True)
    if not result:
        return None
    data = parse_quote(sym, result, datetime.now(timezone.utc))
    _quotes[sym] = data
    return data


@router.get("/batch/{symbols}")
async def get_quotes_batch(symbols: str):
    """Comma-separated: /api/quote/batch/AAPL,MSFT,NVDA (max 30)."""
    sym_list = list(dict.fromkeys(s.strip().upper() for s in symbols.split(",") if s.strip()))
    if len(sym_list) > MAX_BATCH:
        raise HTTPException(status_code=400, detail=f"Max {MAX_BATCH} symbols per batch request")
    fetched = await asyncio.gather(*(_quote(s) for s in sym_list))
    return {s: d for s, d in zip(sym_list, fetched) if d}


@router.get("/{symbol}/history")
async def get_history(symbol: str, range: str = "1D"):
    """Line-chart points: /api/quote/AAPL/history?range=1D|1W|1M|3M|YTD|1Y|5Y"""
    key = range.upper()
    if key not in HISTORY_RANGES:
        raise HTTPException(status_code=400, detail=f"range must be one of {', '.join(HISTORY_RANGES)}")
    sym = symbol.upper()
    cache = _history[key]
    if sym in cache:
        return cache[sym]
    interval, yrange, prepost, _ = HISTORY_RANGES[key]
    result = await fetch_chart(sym, interval, yrange, prepost)
    if not result:
        raise HTTPException(status_code=404, detail=f"No history for {sym}")
    data = parse_history(result, key)
    cache[sym] = data
    return data


@router.get("/{symbol}")
async def get_quote(symbol: str):
    sym = symbol.upper()
    data = await _quote(sym)
    if not data:
        raise HTTPException(status_code=404, detail=f"Could not fetch price for {sym}")
    return data
