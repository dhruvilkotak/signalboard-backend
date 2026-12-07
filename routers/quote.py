"""
routers/quote.py
Live quotes from Yahoo Finance (server-to-server, no key).
Fetching: services/yahoo_chart.py · Parsing: services/quote_parser.py
"""
import asyncio
import logging
from datetime import datetime, timezone

from cachetools import TTLCache
from fastapi import APIRouter, HTTPException

from services.price_history import RANGES, parse_history
from services.quote_parser import parse_quote
from services.yahoo_chart import fetch_chart

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_BATCH = 30

# Quotes: 30 s so polling clients share one Yahoo call
_quotes: TTLCache = TTLCache(maxsize=300, ttl=30)

async def _quote(sym: str) -> dict | None:
    if sym in _quotes:
        return _quotes[sym]
    result = await fetch_chart(sym, "5m", "1d", prepost=True)
    if not result:
        return None
    try:
        data = parse_quote(sym, result, datetime.now(timezone.utc))
    except Exception as e:  # one odd symbol must never fail the whole batch
        logger.error(f"Quote parse failed for {sym}: {e}")
        return None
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


# History: one cache per range length, so repeat views share one Yahoo call
_history = {r: TTLCache(maxsize=300, ttl=ttl) for r, (_, _, ttl) in RANGES.items()}


@router.get("/{symbol}/history")
async def get_history(symbol: str, range: str = "1D"):
    """Price points for the simple chart: ?range=1D|1W|1M|3M|YTD|1Y|5Y."""
    sym, rng = symbol.upper(), range.upper()
    if rng not in RANGES:
        raise HTTPException(status_code=400, detail=f"range must be one of {', '.join(RANGES)}")
    cache = _history[rng]
    if sym in cache:
        return cache[sym]
    interval, yrange, _ = RANGES[rng]
    result = await fetch_chart(sym, interval, yrange)
    if not result:
        raise HTTPException(status_code=404, detail=f"No history for {sym}")
    data = parse_history(sym, rng, result)
    cache[sym] = data
    return data


@router.get("/{symbol}")
async def get_quote(symbol: str):
    sym = symbol.upper()
    data = await _quote(sym)
    if not data:
        raise HTTPException(status_code=404, detail=f"Could not fetch price for {sym}")
    return data
