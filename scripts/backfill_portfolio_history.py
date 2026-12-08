"""
One-time backfill of the daily account-value chart for days before the
snapshot job existed. Rebuilds each past trading day's value from trade
history + that day's closing prices (see services/portfolio_backfill.py).

    cd /home/kotakdhruvil/signalboard-backend && source venv/bin/activate
    python scripts/backfill_portfolio_history.py              # dry run: prints values, writes nothing
    python scripts/backfill_portfolio_history.py --apply      # writes
    python scripts/backfill_portfolio_history.py --uid <uid>  # one user only

Today's point is left alone (the 4:10 PM ET job owns it). Safe to re-run:
writing a day again just overwrites that day. Also moves `history_since`
back to the first backfilled day so the 1M/3M/… buttons show.
"""
import argparse
import asyncio
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.firebase_service import get_db, init_firebase  # noqa: E402
from services.portfolio_backfill import replay_values, trade_day, yahoo_closes, yahoo_range_for  # noqa: E402
from services.portfolio_history_service import today_et  # noqa: E402
from services.yahoo_chart import fetch_chart  # noqa: E402


def load_user(db, uid):
    u = db.collection("users").document(uid)
    summary = (u.collection("portfolio").document("summary").get().to_dict()) or {}
    strategies = [d.to_dict() or {} for d in u.collection("strategies").stream()]
    positions = ([d.to_dict() or {} for d in u.collection("manual_positions").stream()]
                 + [d.to_dict() or {} for d in u.collection("strategy_positions").stream()])
    trades = ([d.to_dict() or {} for d in u.collection("manual_trades").stream()]
              + [d.to_dict() or {} for d in u.collection("strategy_trades").stream()])
    return summary, strategies, positions, trades


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--uid")
    args = ap.parse_args()

    init_firebase()
    db = get_db()
    today = today_et()

    uids = [args.uid] if args.uid else [
        d.reference.path.split("/")[1]
        for d in db.collection_group("portfolio").stream() if d.id == "summary"
    ]
    users = {}
    for uid in uids:
        summary, strategies, positions, trades = load_user(db, uid)
        if not summary:
            continue
        starts = [trade_day(summary.get("created_at"))] + [trade_day(t.get("timestamp")) for t in trades]
        starts = [s for s in starts if s]
        if not starts or min(starts) >= today:
            print(f"skip  {uid}: nothing before today")
            continue
        users[uid] = (summary, strategies, positions, trades, min(starts))
    if not users:
        print("nothing to backfill"); return

    earliest = min(u[4] for u in users.values())
    rng = yahoo_range_for(earliest, today)
    spy = yahoo_closes(await fetch_chart("SPY", "1d", rng))
    if not spy:
        print("couldn't load trading days from Yahoo (SPY); try again later"); return
    symbols = sorted({p.get("symbol") for u in users.values() for p in (*u[2], *u[3]) if p.get("symbol")})
    closes = {}
    for sym in symbols:
        closes[sym] = yahoo_closes(await fetch_chart(sym, "1d", rng))
        if not closes[sym]:
            print(f"warn  no closes for {sym}; using its last trade price")

    for uid, (summary, strategies, positions, trades, start) in users.items():
        cash_now = float(summary.get("available_cash", 0) or 0) + sum(
            float(s.get("cash_in_strategy", 0) or 0) for s in strategies)
        shares_now = defaultdict(float)
        for p in positions:
            shares_now[p.get("symbol")] += float(p.get("shares", 0) or 0)
        deposits = float(summary.get("total_deposited", 0) or 0) - float(summary.get("total_withdrawn", 0) or 0)
        days = [d for d in spy if start <= d < today]
        points = replay_values(cash_now=cash_now, shares_now=shares_now, trades=trades,
                               days=days, closes=closes, deposits=deposits)
        if not points:
            print(f"skip  {uid}: no trading days between {start} and today"); continue

        first = min(points)
        print(f"\n{uid}: {len(points)} days {first} → {max(points)} (deposits ${deposits:,.2f})")
        for k in sorted(points)[-5:]:
            print(f"   {k}  ${points[k]['v']:,.2f}")

        if args.apply:
            by_year = defaultdict(dict)
            for k, v in points.items():
                by_year[k[:4]][k] = v
            hist = db.collection("users").document(uid).collection("portfolio_history")
            batch = db.batch()
            for year, pts in by_year.items():
                batch.set(hist.document(year), {"points": pts}, merge=True)
            since = summary.get("history_since")
            if not since or first < since:
                batch.set(db.collection("users").document(uid).collection("portfolio").document("summary"),
                          {"history_since": first}, merge=True)
            batch.commit()
            print(f"   written; history_since = {min(first, since) if since else first}")

    if not args.apply:
        print("\nDry run — nothing written. Re-run with --apply to save.")


if __name__ == "__main__":
    asyncio.run(main())
