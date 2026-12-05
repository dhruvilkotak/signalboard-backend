"""
routers/portfolio_history.py
  GET /api/portfolio/history?range=1W|1M|3M|YTD|1Y|5Y|ALL
  -> { range, points: [{date, value, deposits}] }   (oldest first; 5Y/ALL weekly)
  POST /api/portfolio/history/snapshot?force=   (admin) record today now
Reads 1 doc per year in the range. Today's live value is added by the app
from the overview, so this only returns closed days.
"""
from fastapi import APIRouter, Depends, HTTPException, Query
from middleware.auth import get_current_user
from middleware.admin_auth import require_admin
from services.portfolio_history_math import RANGES

router = APIRouter()
history_svc = None


@router.get("/history")
async def get_portfolio_history(range: str = Query("1M"), user=Depends(get_current_user)):
    key = range.upper()
    if key not in RANGES:
        raise HTTPException(400, f"range must be one of {', '.join(RANGES)}")
    if not history_svc:
        raise HTTPException(503, "History service not initialised")
    return await history_svc.get_history(user["uid"], key)


@router.post("/history/snapshot")
async def snapshot_now(force: bool = Query(False), admin=Depends(require_admin)):
    """Admin: record today's point now (e.g. right after deploy). `force`
    skips the market-open check. Re-running the same day just overwrites it."""
    if not history_svc:
        raise HTTPException(503, "History service not initialised")
    return await history_svc.snapshot_all(check_market=not force)
