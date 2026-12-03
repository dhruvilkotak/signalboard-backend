"""
services/yahoo_chart.py
Thin client for Yahoo Finance's v8 chart API (no API key needed).
Returns the raw `chart.result[0]` dict, or None on any failure.
Parsing lives in services/quote_parser.py so it can be tested without network.
"""
import logging
import httpx

logger = logging.getLogger(__name__)

CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Accept": "application/json",
}


async def fetch_chart(symbol: str, interval: str, range_: str, prepost: bool = False) -> dict | None:
    params = {"interval": interval, "range": range_, "includePrePost": str(prepost).lower()}
    try:
        async with httpx.AsyncClient(timeout=10, headers=HEADERS) as client:
            res = await client.get(CHART_URL.format(symbol=symbol), params=params)
            res.raise_for_status()
            result = res.json().get("chart", {}).get("result") or []
        return result[0] if result else None
    except Exception as e:
        logger.error(f"Yahoo chart fetch failed for {symbol} ({interval}/{range_}): {e}")
        return None
