"""
scripts/yahoo_probe.py — check what Yahoo really returns, from the VM.
Usage: python scripts/yahoo_probe.py AAPL ORCL
Prints the parsed quote plus the raw meta keys the parser depends on.
"""
import asyncio
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.quote_parser import parse_quote  # noqa: E402
from services.yahoo_chart import fetch_chart  # noqa: E402

KEYS = ["exchangeName", "fullExchangeName", "instrumentType", "longName",
        "previousClose", "chartPreviousClose", "currentTradingPeriod", "tradingPeriods"]


async def main(symbols):
    for sym in symbols:
        result = await fetch_chart(sym, "5m", "1d", prepost=True)
        if not result:
            print(sym, "-> no data")
            continue
        meta = result.get("meta", {})
        print(f"\n== {sym} ==")
        print("meta:", json.dumps({k: meta.get(k) for k in KEYS}, indent=2)[:2000])
        q = parse_quote(sym, result, datetime.now(timezone.utc))
        q["spark"] = f"{len(q['spark'])} points"
        print("quote:", json.dumps(q, indent=2))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:] or ["AAPL", "ORCL"]))
