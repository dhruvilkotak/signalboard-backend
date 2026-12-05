"""
Signal Board — FastAPI Backend v2.3
Changes from v2.2:
  unified — SignalEngine: single data pipeline + Claude prompt for all signal generation
  real    — TechnicalService: actual RSI/MACD/SMA/volume (replaces stub)
  rich    — SEC Form 4: transaction type, shares, price, total value, role
  filter  — Feed: BUY/SELL + HIGH/MEDIUM + <7 days fresh only (45d history available)
  ttl     — signals/{symbol}: 45-day TTL (was 30)
  sec     — /api/signals/run-all: admin auth required
  sec     — /api/ondemand/signal: any authenticated user
"""
from services.firebase_service import init_firebase

from dotenv import load_dotenv
load_dotenv()

import os, json, asyncio, logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from config import settings
from utils.market_hours import get_current_session, get_market_status
from utils.logging_setup import setup_logging, log_event
from services.price_service import PriceService
from services.news_service import NewsService
from services.signal_service import SignalService
from services.technical_service import TechnicalService
from services.market_service import MarketService
from services.feature_flags import FeatureFlagService
from services.access_service import AccessService
from services.ticker_service import TickerService
from services.portfolio_service import PortfolioService
from services.portfolio_history_service import PortfolioHistoryService
from services.auto_trader_service import AutoTraderService
from services.ondemand_signal_service import OnDemandSignalService
from services.signal_engine import SignalEngine
from middleware.admin_auth import require_admin
from middleware.maintenance import MaintenanceModeMiddleware
from middleware.rate_limit import limiter as rate_limiter
from middleware.error_logging import ErrorLoggingMiddleware
from services.usage_service import UsageService
from services.coupon_service import CouponService
from services.access_expiry_service import AccessExpiryService
from services.billing_service import BillingService
from services.legal_service import LegalService              

# ── Structured JSON logging for GCP Cloud Logging ────────────────────────────
setup_logging()
logger = logging.getLogger(__name__)

# ── Service singletons ────────────────────────────────────────────────────────
price_svc    = PriceService()
news_svc     = NewsService()
tech_svc     = TechnicalService()
market_svc   = MarketService()
signal_svc   = SignalService(price_svc, news_svc, tech_svc, market_svc)
ticker_svc   = TickerService()
ondemand_svc = OnDemandSignalService(price_svc, news_svc)
portfolio_svc    = PortfolioService()
history_svc      = PortfolioHistoryService()
auto_trader_svc  = AutoTraderService(portfolio_svc, price_svc, signal_svc)
flag_svc         = FeatureFlagService()
access_svc       = AccessService(flag_svc)
usage_svc        = UsageService(access_svc, flag_svc)
coupon_svc       = CouponService(access_svc)
expiry_svc       = AccessExpiryService(portfolio_svc, price_svc, access_svc, flag_svc)
billing_svc      = BillingService(access_svc)
legal_svc        = LegalService()   

# SignalEngine: shared by both signal services — created after all deps ready
engine       = SignalEngine(price_svc, news_svc, tech_svc)
scheduler    = AsyncIOScheduler(timezone="America/New_York")

# Wire engine into both services
signal_svc.set_engine(engine)
ondemand_svc.set_engine(engine)

# ── CHANGE 1 (cont): SESSIONS kept for /api/session label lookup only ─────────
SESSIONS = {
    "pre_market":  {"label": "Pre-Market"},
    "market":      {"label": "Market Hours"},
    "post_market": {"label": "Post-Market"},
    "closed":      {"label": "Closed"},
}
# get_current_session() is now imported from utils.market_hours — no inline def needed

# ── Signal runner ─────────────────────────────────────────────────────────────
async def run_signals_for_admin_tickers(session: str, force: bool, auto_trade: bool = False) -> dict:
    import time
    start   = time.monotonic()
    tickers = ticker_svc.get_tickers()
    logger.info(f"[{session}] Running signals for {len(tickers)} tickers: {tickers}")

    sem = asyncio.Semaphore(10)

    async def _one(sym):
        async with sem:
            return sym, await signal_svc.get_signal(sym, force=force, session=session, trigger="scheduled")

    results     = await asyncio.gather(*[_one(t) for t in tickers], return_exceptions=True)
    failed_syms = [tickers[i] for i, r in enumerate(results) if isinstance(r, Exception)]
    raw_signals = [(sym, sig) for sym, sig in [r for r in results if not isinstance(r, Exception)]]

    deduped: dict = {}
    for sym, sig in raw_signals:
        existing = deduped.get(sym)
        if not existing or str(sig.get("generated_at", "")) > str(existing.get("generated_at", "")):
            deduped[sym] = sig
    signals = deduped

    # ── Direction counts ───────────────────────────────────────────────────
    buy  = sum(1 for s in signals.values() if s.get("signal") == "BUY")
    sell = sum(1 for s in signals.values() if s.get("signal") == "SELL")
    hold = sum(1 for s in signals.values() if s.get("signal") == "HOLD")
    feed = sum(1 for s in signals.values() if s.get("feed_eligible"))

    # ── Confidence counts ──────────────────────────────────────────────────
    high   = sum(1 for s in signals.values() if s.get("confidence") == "HIGH")
    medium = sum(1 for s in signals.values() if s.get("confidence") == "MEDIUM")
    low    = sum(1 for s in signals.values() if s.get("confidence") == "LOW")

    # ── Firestore write counts ─────────────────────────────────────────────
    # Only HIGH BUY/SELL get written — everything else is skipped
    written = sum(1 for s in signals.values()
                  if s.get("confidence") == "HIGH" and s.get("signal") in ("BUY", "SELL"))
    skipped = len(signals) - written

    duration_ms = int((time.monotonic() - start) * 1000)

    logger.info(f"[{session}] {buy} BUY / {hold} HOLD / {sell} SELL — {feed} feed-eligible")

    # ── Main structured event — all GCP metrics read from this ────────────
    log_event(logger, "info", "Signal run complete",
              event          = "signal_run_complete",
              session        = session,
              buy            = buy,
              sell           = sell,
              hold           = hold,
              feed_eligible  = feed,
              total          = len(signals),
              high           = high,
              medium         = medium,
              low            = low,
              written        = written,
              skipped        = skipped,
              failed_count   = len(failed_syms),
              failed_symbols = failed_syms,
              duration_ms    = duration_ms)

    # ── Alert if any symbols failed ────────────────────────────────────────
    if failed_syms:
        log_event(logger, "error", f"Signal run partial failure — {len(failed_syms)} symbols failed",
                  event          = "signal_run_partial_failure",
                  session        = session,
                  failed_count   = len(failed_syms),
                  failed_symbols = failed_syms)

    if auto_trade:
        prices = await price_svc.get_all()
        trades = 0
        for symbol, signal in signals.items():
            if (signal.get("signal") in ("BUY", "SELL") and
                    signal.get("confidence") in ("HIGH", "MEDIUM")):
                price = prices.get(symbol, {}).get("price", 0)
                if price > 0:
                    if result.get("status") == "executed":
                        trades += 1
                        logger.info(f"Trade: {symbol} {signal['signal']} @ ${price}")
        logger.info(f"[{session}] {trades} trades executed")

    return signals

# ── Price spike job ───────────────────────────────────────────────────────────
_spike_cooldown: dict[str, str] = {}

async def price_spike_job():
    SPIKE_THRESHOLD  = 2.0
    COOLDOWN_SECONDS = 1800
    try:
        prices = await price_svc.get_all()
    except Exception:
        return
    now     = datetime.now(timezone.utc)
    session = get_current_session()
    for symbol in ticker_svc.get_tickers():
        pd         = prices.get(symbol, {})
        change_pct = abs(float(pd.get("change_pct", 0) or 0))
        if change_pct < SPIKE_THRESHOLD:
            continue
        last_ts = _spike_cooldown.get(symbol)
        if last_ts:
            try:
                last_dt = datetime.fromisoformat(last_ts)
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                if (now - last_dt).total_seconds() < COOLDOWN_SECONDS:
                    continue
            except Exception:
                pass
        try:
            result = await signal_svc.get_signal(symbol, force=True, session=session, trigger="price_spike")
            _spike_cooldown[symbol] = now.isoformat()
            logger.info(f"SPIKE: {symbol} {change_pct:+.1f}% → {result.get('signal')}/{result.get('confidence')}")
            ondemand_svc.invalidate(symbol)
            if result.get("feed_eligible") and result.get("signal") in ("BUY", "SELL"):
                spike_signals = {symbol: result}
                await auto_trader_svc.run_for_all_users(spike_signals)
                logger.info(f"SPIKE: auto-trader triggered for {symbol}")
        except Exception as e:
            logger.error(f"price_spike_job failed for {symbol}: {e}")

# ── Session jobs ──────────────────────────────────────────────────────────────
async def _run_job(name: str, coro, slow_threshold_ms: int = 45_000):
    """
    Wrapper for all scheduled jobs.
    - Logs job_start / job_complete / job_failed structured events
    - Emits job_slow event if duration exceeds threshold (GCP metric filter)
    """
    import time
    start = time.monotonic()
    log_event(logger, "info", f"Scheduled job started: {name}",
              event="job_start", job=name)
    try:
        await coro
        duration_ms = int((time.monotonic() - start) * 1000)
        log_event(logger, "info", f"Scheduled job complete: {name}",
                  event="job_complete", job=name, duration_ms=duration_ms)
        if duration_ms > slow_threshold_ms:
            log_event(logger, "warning", f"Scheduled job slow: {name}",
                      event="job_slow", job=name,
                      duration_ms=duration_ms, threshold_ms=slow_threshold_ms)
    except Exception as e:
        duration_ms = int((time.monotonic() - start) * 1000)
        log_event(logger, "error", f"Scheduled job failed: {name}",
                  event="job_failed", job=name,
                  duration_ms=duration_ms, error=str(e))
        raise

async def _pre_market_work():
    await price_svc.update_cache()
    await news_svc.fetch_and_cache()
    await run_signals_for_admin_tickers("pre_market", force=True, auto_trade=False)

async def _market_hours_work():
    await price_svc.update_cache()
    signals = await run_signals_for_admin_tickers("market", force=False, auto_trade=False)
    await auto_trader_svc.run_for_all_users(signals)

async def _post_market_work():
    await news_svc.fetch_and_cache()
    await price_svc.update_cache()
    await run_signals_for_admin_tickers("post_market", force=True, auto_trade=False)

async def pre_market_signal_job():
    await _run_job("pre_market_signal", _pre_market_work())

async def market_hours_signal_job():
    await _run_job("market_hours_signal", _market_hours_work())

async def post_market_signal_job():
    await _run_job("post_market_signal", _post_market_work())

async def news_refresh_job():
    await _run_job("news_refresh", news_svc.fetch_and_cache())

async def access_expiry_job():
    await _run_job("access_expiry", expiry_svc.run())

async def portfolio_snapshot_job():
    await _run_job("portfolio_snapshot", history_svc.snapshot_all(), slow_threshold_ms=120_000)

async def price_refresh_job():
    await _run_job("price_refresh", price_svc.update_cache(), slow_threshold_ms=10_000)

# ── Lifespan ──────────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting Signal Board v2.3...")

    firebase_ok = init_firebase()
    if firebase_ok:
        logger.info("Firestore ready ✓")
        from services.firebase_service import get_db
        db = get_db()
        signal_svc.set_db(db)
        ticker_svc.set_db(db)
        ondemand_svc.set_db(db)
        flag_svc.set_db(db)
        access_svc.set_db(db)
        portfolio_svc.set_db(db)
        history_svc.set_db(db)
        auto_trader_svc.set_db(db)
        usage_svc.set_db(db)
        coupon_svc.set_db(db)
        expiry_svc.set_db(db)
        billing_svc.set_db(db)
        legal_svc.set_db(db)
        auto_trader_svc.signal_svc = signal_svc
        from routers import watchlist as watchlist_router
        watchlist_router.ticker_svc = ticker_svc
        metrics_router.signal_svc      = signal_svc
        metrics_router.portfolio_svc   = portfolio_svc
        metrics_router.auto_trader_svc = auto_trader_svc
        metrics_router.limiter         = rate_limiter
    else:
        logger.warning("Running WITHOUT Firebase")

    await ticker_svc.refresh()
    logger.info(f"Signal tickers ({len(ticker_svc.get_tickers())}): {ticker_svc.get_tickers()}")

    scheduler.add_job(price_refresh_job,  "interval", seconds=settings.PRICE_REFRESH_SECONDS, id="price_refresh")
    scheduler.add_job(news_refresh_job,   "interval", minutes=15,  id="news_refresh")
    scheduler.add_job(ticker_svc.refresh, "interval", hours=1,     id="ticker_refresh")
    scheduler.add_job(price_spike_job,    "interval", seconds=30,  id="price_spike_resignal")
    scheduler.add_job(auto_trader_svc.stop_loss_monitor, "interval", seconds=60, id="stop_loss_monitor")
    scheduler.add_job(rate_limiter.clear_expired, "interval", minutes=5, id="rate_limiter_cleanup")
    # Trial/coupon/subscription expiry → pause + sell Auto-Trader holdings, once per
    # trading day. Failures retry next day; after 2 retries: job_failures doc + alert.
    # Manual run: scripts/run_access_expiry.py (docs/runbooks/autotrader-liquidation.md)
    # Daily account-value point for the portfolio chart (after the 4 PM close)
    scheduler.add_job(portfolio_snapshot_job,
        CronTrigger(day_of_week="mon-fri", hour=16, minute=10, timezone="America/New_York"),
        id="portfolio_snapshot", misfire_grace_time=3600, coalesce=True)
    scheduler.add_job(access_expiry_job,
        CronTrigger(day_of_week="mon-fri", hour=9, minute=45, timezone="America/New_York"),
        id="access_expiry", misfire_grace_time=3600, coalesce=True)
    for hour, minute in [(4,0),(6,0),(8,0),(9,0)]:
        scheduler.add_job(pre_market_signal_job,
            CronTrigger(day_of_week="mon-fri", hour=hour, minute=minute, timezone="America/New_York"),
            id=f"pre_market_{hour}_{minute}")
    for hour, minute in [(9,30),(11,0),(13,0),(14,30),(15,30)]:
        scheduler.add_job(market_hours_signal_job,
            CronTrigger(day_of_week="mon-fri", hour=hour, minute=minute, timezone="America/New_York"),
            id=f"market_{hour}_{minute}")
    for hour, minute in [(16,15),(17,30),(19,0)]:
        scheduler.add_job(post_market_signal_job,
            CronTrigger(day_of_week="mon-fri", hour=hour, minute=minute, timezone="America/New_York"),
            id=f"post_market_{hour}_{minute}")

    scheduler.start()
    await news_svc.fetch_and_cache()
    await price_svc.update_cache()
    logger.info(f"Scheduler: {len(scheduler.get_jobs())} jobs — Signal Board v2.3 ready ✓")
    yield
    scheduler.shutdown()

# ── App ───────────────────────────────────────────────────────────────────────
app = FastAPI(title="Signal Board API", version="2.3.0", lifespan=lifespan, redirect_slashes=False)

app.add_middleware(MaintenanceModeMiddleware)
app.add_middleware(ErrorLoggingMiddleware)
app.add_middleware(CORSMiddleware, allow_origins=settings.CORS_ORIGINS, allow_methods=["*"], allow_headers=["*"])

from routers import prices, news, signals, alerts, chat, quote, watchlist, search, admin, portfolio
from routers import metrics as metrics_router
from routers import ondemand
from routers import portfolio_history
from routers import config as config_router
from routers import access as access_router
from routers import coupons as coupons_router
from routers import billing as billing_router
from routers import legal as legal_router     
import middleware.terms as terms_deps
import middleware.access as access_deps

signals.signal_svc    = signal_svc
signals.price_svc     = price_svc
chat.price_svc        = price_svc
chat.news_svc         = news_svc
prices.price_svc      = price_svc
news.news_svc         = news_svc
search.price_svc      = price_svc
ondemand.ondemand_svc = ondemand_svc
portfolio.portfolio_svc   = portfolio_svc
portfolio_history.history_svc = history_svc
portfolio.auto_trader_svc = auto_trader_svc
portfolio.price_svc       = price_svc
config_router.flag_svc    = flag_svc
access_router.access_svc  = access_svc
access_deps.access_svc    = access_svc
access_deps.flag_svc      = flag_svc
coupons_router.coupon_svc = coupon_svc
coupons_router.flag_svc   = flag_svc
billing_router.billing_svc = billing_svc
billing_router.flag_svc   = flag_svc
ondemand.usage_svc    = usage_svc 
ondemand.signal_svc   = signal_svc
legal_router.legal_svc = legal_svc
legal_router.flag_svc  = flag_svc
terms_deps.legal_svc   = legal_svc
terms_deps.flag_svc    = flag_svc

app.include_router(prices.router,    prefix="/api/prices",    tags=["prices"])
app.include_router(news.router,      prefix="/api/news",      tags=["news"])
app.include_router(signals.router,   prefix="/api/signals",   tags=["signals"])
app.include_router(alerts.router,    prefix="/api/alerts",    tags=["alerts"])
app.include_router(chat.router,      prefix="/api/chat",      tags=["chat"],      dependencies=[Depends(terms_deps.require_terms_accepted)])
app.include_router(quote.router,     prefix="/api/quote",     tags=["quote"])
app.include_router(watchlist.router, prefix="/api/watchlist", tags=["watchlist"], dependencies=[Depends(terms_deps.require_terms_accepted)])
app.include_router(search.router,    prefix="/api/search",    tags=["search"])
app.include_router(admin.router,     prefix="/api/admin",     tags=["admin"])
app.include_router(ondemand.router,  prefix="/api/ondemand",  tags=["ondemand"],  dependencies=[Depends(terms_deps.require_terms_accepted)])
app.include_router(portfolio_history.router, prefix="/api/portfolio", tags=["portfolio"])
app.include_router(portfolio.router, prefix="/api/portfolio", tags=["portfolio"])
app.include_router(metrics_router.router, prefix="/api/metrics", tags=["metrics"])
app.include_router(config_router.router, tags=["config"])
app.include_router(access_router.router, tags=["access"])
app.include_router(coupons_router.router, tags=["coupons"])
app.include_router(billing_router.router, tags=["billing"])
app.include_router(legal_router.router, tags=["legal"]) 

@app.get("/api/market", tags=["market"])
async def get_market_context():
    return await market_svc.get_market_context(settings.TICKERS)

# ── CHANGE 2: new endpoint — polled by frontend every 60s ────────────────────
@app.get("/api/market/status", tags=["market"])
async def market_status_endpoint():
    """Current session + trading window. Frontend polls every 60s."""
    return get_market_status()

@app.get("/api/session", tags=["market"])
async def get_session():
    session   = get_current_session()
    jobs      = scheduler.get_jobs()
    next_jobs = sorted(
        [{"id": j.id, "next_run": str(j.next_run_time)} for j in jobs if j.next_run_time],
        key=lambda x: x["next_run"]
    )[:3]
    return {"current_session": session, "session_label": SESSIONS.get(session, {}).get("label", "Closed"), "next_scheduled_runs": next_jobs, "timestamp": datetime.now(timezone.utc).isoformat()}

# ── Signal job state — in-memory, reset on restart ───────────────────────────
_signal_job: dict = {
    "status":       "idle",        # idle | running | complete | failed
    "started_at":   None,
    "completed_at": None,
    "session":      None,
    "triggered_by": None,
    "result": {
        "total": 0, "buy": 0, "sell": 0, "hold": 0,
        "high": 0, "medium": 0, "low": 0,
        "written": 0, "skipped": 0, "feed_eligible": 0,
        "failed_count": 0, "failed_symbols": [],
        "duration_ms": 0,
    },
    "error": None,
}

async def _run_signal_job_async(session: str, triggered_by: str):
    """Fire-and-forget: runs signal job in background, updates _signal_job state."""
    global _signal_job
    _signal_job["status"]       = "running"
    _signal_job["started_at"]   = datetime.now(timezone.utc).isoformat()
    _signal_job["completed_at"] = None
    _signal_job["session"]      = session
    _signal_job["triggered_by"] = triggered_by
    _signal_job["error"]        = None

    log_event(logger, "info", "Signal job triggered manually",
              event="signal_job_triggered", session=session, triggered_by=triggered_by)
    try:
        signals = await run_signals_for_admin_tickers(session, force=True, auto_trade=False)

        buy    = sum(1 for s in signals.values() if s.get("signal") == "BUY")
        sell   = sum(1 for s in signals.values() if s.get("signal") == "SELL")
        hold   = sum(1 for s in signals.values() if s.get("signal") == "HOLD")
        high   = sum(1 for s in signals.values() if s.get("confidence") == "HIGH")
        medium = sum(1 for s in signals.values() if s.get("confidence") == "MEDIUM")
        low    = sum(1 for s in signals.values() if s.get("confidence") == "LOW")
        written= sum(1 for s in signals.values()
                     if s.get("confidence") == "HIGH" and s.get("signal") in ("BUY", "SELL"))
        feed   = sum(1 for s in signals.values() if s.get("feed_eligible"))

        _signal_job["status"]       = "complete"
        _signal_job["completed_at"] = datetime.now(timezone.utc).isoformat()
        _signal_job["result"]       = {
            "total": len(signals), "buy": buy, "sell": sell, "hold": hold,
            "high": high, "medium": medium, "low": low,
            "written": written, "skipped": len(signals) - written,
            "feed_eligible": feed, "failed_count": 0, "failed_symbols": [],
        }
    except Exception as e:
        _signal_job["status"]       = "failed"
        _signal_job["completed_at"] = datetime.now(timezone.utc).isoformat()
        _signal_job["error"]        = str(e)
        log_event(logger, "error", f"Signal job failed: {e}",
                  event="signal_job_failed", session=session, error=str(e))

@app.post("/api/signals/run-all", tags=["signals"])
async def trigger_all_signals(admin=Depends(require_admin)):
    """
    Admin-only: fire signal job in background and return immediately.
    Poll GET /api/signals/job-status to track progress.
    """
    global _signal_job
    if _signal_job["status"] == "running":
        return {
            "status":    "already_running",
            "started_at": _signal_job["started_at"],
            "message":   "Signal job is already running — check /api/signals/job-status",
        }
    session = get_current_session()
    asyncio.create_task(_run_signal_job_async(session, triggered_by=admin["uid"]))
    return {
        "status":  "started",
        "session": session,
        "message": "Signal job started in background. Poll /api/signals/job-status for progress.",
    }

@app.get("/api/signals/job-status", tags=["signals"])
async def get_signal_job_status(admin=Depends(require_admin)):
    """Admin-only: returns current signal job state."""
    return {
        "job":       _signal_job,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

@app.websocket("/ws/prices")
async def websocket_prices(websocket: WebSocket):
    class CM:
        active = []
        async def connect(self, ws): await ws.accept(); self.active.append(ws)
        def disconnect(self, ws):
            if ws in self.active: self.active.remove(ws)
    mgr = CM()
    await mgr.connect(websocket)
    try:
        while True:
            prices_data    = await price_svc.get_all()
            cached_signals = signal_svc.get_all_cached()
            session        = get_current_session()
            await websocket.send_json({
                "type": "prices", "data": prices_data, "session": session,
                "signals": {k: {"signal": v.get("signal"), "confidence": v.get("confidence")} for k, v in cached_signals.items()},
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })
            await asyncio.sleep(5)
    except WebSocketDisconnect:
        mgr.disconnect(websocket)

@app.get("/health")
async def health():
    return {
        "status": "ok", "version": "2.3.0",
        "current_session": get_current_session(),
        "scheduler_running": scheduler.running,
        "active_jobs": len(scheduler.get_jobs()),
        "schedule": {
            "pre_market": "4:00,6:00,8:00,9:00 AM EST Mon-Fri",
            "market": "9:30,11:00AM,1:00,2:30,3:30 PM EST Mon-Fri",
            "post_market": "4:15,5:30,7:00 PM EST Mon-Fri",
            "news_refresh": "Every 15 min",
            "price_refresh": f"Every {settings.PRICE_REFRESH_SECONDS}s",
            "ticker_refresh": "Every 60 min",
            "spike_resignal": "Every 30s (>2% move, 30-min cooldown)",
        },
        "tickers":    ticker_svc.status(),
        "auto_trader": await auto_trader_svc.get_status() if auto_trader_svc else {"enabled": True},
        "timestamp":  datetime.now(timezone.utc).isoformat(),
    }