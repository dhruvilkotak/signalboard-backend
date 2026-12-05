"""
services/portfolio_history_service.py
Daily portfolio-value snapshots for the account-value chart.

Storage: users/{uid}/portfolio_history/{YYYY}
  { "points": { "2026-12-04": {"v": 10660.05, "d": 10000.0}, ... } }
One doc per user per year (~252 points, ~10 KB): a 5-year chart is 5–6
reads. Writing a day again just overwrites that day (safe to re-run).

Daily job (after the close, trading days only):
  4 collection-group reads (every summary, position and strategy doc read
  once), quotes for held symbols, then 1 write per user. The first time a
  user gets a point, `history_since` is set on their portfolio summary (one
  write, ever) — the app reads it with the overview to know which ranges
  have data.
"""
import asyncio
import logging
from datetime import date, datetime
from zoneinfo import ZoneInfo

from services.portfolio_history_math import compute_totals, select_points, uid_from_path, years_needed
from services.yahoo_chart import fetch_chart

logger = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")
QUOTE_CONCURRENCY = 8


def today_et() -> date:
    return datetime.now(ET).date()


async def close_prices(symbols: list[str]) -> dict:
    """Today's regular-session price per symbol (Yahoo chart meta)."""
    sem = asyncio.Semaphore(QUOTE_CONCURRENCY)

    async def one(sym):
        async with sem:
            r = await fetch_chart(sym, "1d", "1d")
            p = ((r or {}).get("meta") or {}).get("regularMarketPrice")
            return sym, p

    results = await asyncio.gather(*(one(s) for s in symbols))
    return {s: p for s, p in results if p}


async def traded_today(day: date) -> bool:
    """Did the US market trade today? (SPY's last regular trade is today.)
    If Yahoo can't tell us, assume yes — an extra flat point is harmless."""
    r = await fetch_chart("SPY", "1d", "1d")
    ts = ((r or {}).get("meta") or {}).get("regularMarketTime")
    if not ts:
        return True
    return datetime.fromtimestamp(ts, ET).date() == day


class PortfolioHistoryService:
    def __init__(self):
        self._db = None

    def set_db(self, db) -> None:
        self._db = db

    async def _run(self, fn):
        return await asyncio.get_running_loop().run_in_executor(None, fn)

    def _history(self, uid):
        return self._db.collection("users").document(uid).collection("portfolio_history")

    # ── Daily snapshot ────────────────────────────────────────────────────────
    def _load_all(self):
        """Every user's summary, positions and strategies — each doc read once."""
        summaries, manual, strategies, strat_pos = {}, {}, {}, {}
        for d in self._db.collection_group("portfolio").stream():
            uid = uid_from_path(d.reference.path, "portfolio")
            if uid and d.id == "summary":
                summaries[uid] = d.to_dict() or {}
        for d in self._db.collection_group("manual_positions").stream():
            uid = uid_from_path(d.reference.path, "manual_positions")
            if uid: manual.setdefault(uid, []).append(d.to_dict() or {})
        for d in self._db.collection_group("strategies").stream():
            uid = uid_from_path(d.reference.path, "strategies")
            if uid: strategies.setdefault(uid, {})[d.id] = d.to_dict() or {}
        for d in self._db.collection_group("strategy_positions").stream():
            uid = uid_from_path(d.reference.path, "strategy_positions")
            if uid: strat_pos.setdefault(uid, []).append(d.to_dict() or {})
        return summaries, manual, strategies, strat_pos

    async def snapshot_all(self, day: date | None = None, *, check_market: bool = True) -> dict:
        if not self._db:
            return {"skipped": "no db"}
        day = day or today_et()
        if check_market and not await traded_today(day):
            logger.info(f"portfolio_snapshot: market closed on {day}, skipping")
            return {"skipped": "market closed"}

        summaries, manual, strategies, strat_pos = await self._run(self._load_all)
        symbols = sorted({p.get("symbol") for lst in (*manual.values(), *strat_pos.values())
                          for p in lst if p.get("symbol")})
        prices = await close_prices(symbols) if symbols else {}
        totals = compute_totals(summaries, manual, strategies, strat_pos, prices)

        key = day.isoformat()
        def _write():
            batch, n = self._db.batch(), 0
            ops = 0
            for uid, t in totals.items():
                ref = self._history(uid).document(str(day.year))
                batch.set(ref, {"points": {key: {"v": t["value"], "d": t["deposits"]}}}, merge=True)
                ops += 1
                if not summaries[uid].get("history_since"):
                    summary_ref = self._db.collection("users").document(uid).collection("portfolio").document("summary")
                    batch.set(summary_ref, {"history_since": key}, merge=True)
                    ops += 1
                n += 1
                if ops >= 400:                         # Firestore batch limit is 500
                    batch.commit(); batch = self._db.batch(); ops = 0
            batch.commit()
            return n
        written = await self._run(_write)
        logger.info(f"portfolio_snapshot: {written} users, {len(symbols)} symbols, {len(prices)} priced, day={key}")
        return {"users": written, "symbols": len(symbols), "priced": len(prices), "day": key}

    # ── Read for the chart ────────────────────────────────────────────────────
    async def get_history(self, uid: str, range_key: str, today: date | None = None) -> dict:
        today = today or today_et()
        years = years_needed(range_key, today)

        def _read():
            col = self._history(uid)
            if years is None:
                docs = list(col.stream())
            else:
                docs = [d for d in self._db.get_all([col.document(str(y)) for y in years]) if d.exists]
            return [d.to_dict() or {} for d in docs]

        year_docs = await self._run(_read)
        points = select_points(year_docs, range_key, today)
        return {"range": range_key, "points": points}
