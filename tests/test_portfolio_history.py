"""
tests/test_portfolio_history.py — daily account-value history.
Pure math, the snapshot job (fake Firestore + fake prices) and the endpoint.
Run: pytest tests/test_portfolio_history.py
"""
import asyncio
import os
import sys
from datetime import date
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from services import portfolio_history_service as svc_mod  # noqa: E402
from services.portfolio_history_math import (  # noqa: E402
    compute_totals, range_start, select_points, uid_from_path, weekly, years_needed,
)
from services.portfolio_history_service import PortfolioHistoryService  # noqa: E402


# ── math ─────────────────────────────────────────────────────────────────────
def test_uid_from_path():
    assert uid_from_path("users/u1/manual_positions/ORCL", "manual_positions") == "u1"
    assert uid_from_path("other/u1/manual_positions/ORCL", "manual_positions") is None
    assert uid_from_path("users/u1/x/y/manual_positions/ORCL", "manual_positions") is None


def test_compute_totals_matches_overview_formula():
    t = compute_totals(
        summaries={"u1": {"available_cash": 1000, "total_deposited": 10000, "total_withdrawn": 500}},
        manual={"u1": [{"symbol": "ORCL", "shares": 10}, {"symbol": "ZZZ", "shares": 1, "current_value": 50}]},
        strategies={"u1": {"aggressive": {"cash_in_strategy": 300}, "income": {"cash_in_strategy": 0}}},
        strat_positions={"u1": [{"symbol": "NVDA", "shares": 2, "strategy_key": "aggressive"}]},
        prices={"ORCL": 110.0, "NVDA": 150.0},
    )
    # 1000 cash + 1100 ORCL + 50 ZZZ (no price -> stored value) + 300 + 300 NVDA
    assert t == {"u1": {"value": 2750.0, "deposits": 9500.0}}


def test_ranges_and_years():
    today = date(2026, 12, 4)
    assert range_start("1W", today) == date(2026, 11, 27)
    assert range_start("YTD", today) == date(2026, 1, 1)
    assert range_start("ALL", today) is None
    assert years_needed("1M", today) == [2026]
    assert years_needed("1M", date(2027, 1, 10)) == [2026, 2027]
    assert years_needed("5Y", today) == [2021, 2022, 2023, 2024, 2025, 2026]
    assert years_needed("ALL", today) is None


def test_select_points_filters_merges_and_thins():
    docs = [
        {"points": {"2025-12-30": {"v": 9900, "d": 10000}, "2025-12-31": {"v": 9950, "d": 10000}}},
        {"points": {"2026-12-01": {"v": 10500, "d": 10000}, "2026-12-03": {"v": 10600, "d": 10000},
                    "2026-12-04": {"v": 10660, "d": 10000}}},
    ]
    today = date(2026, 12, 4)
    one_w = select_points(docs, "1W", today)
    assert [p["date"] for p in one_w] == ["2026-12-01", "2026-12-03", "2026-12-04"]
    assert one_w[-1] == {"date": "2026-12-04", "value": 10660, "deposits": 10000}
    all_pts = select_points(docs, "ALL", today)
    # weekly: last point of each ISO week, oldest first
    assert [p["date"] for p in all_pts] == ["2025-12-31", "2026-12-04"]


def test_weekly_keeps_last_point():
    pts = [{"date": f"2026-11-{d:02d}"} for d in (2, 3, 4, 9, 10)]
    assert [p["date"] for p in weekly(pts)] == ["2026-11-04", "2026-11-10"]
    assert weekly([]) == []


# ── fake Firestore ───────────────────────────────────────────────────────────
class Snap:
    def __init__(self, path, data):
        self.path, self._data = path, data
        self.id = path.split("/")[-1]
        self.reference = type("R", (), {"path": path})()
        self.exists = data is not None

    def to_dict(self):
        return dict(self._data or {})


class Ref:
    def __init__(self, db, path):
        self.db, self.path = db, path
        self.id = path.split("/")[-1]

    def collection(self, name):
        return Col(self.db, f"{self.path}/{name}")

    def get(self):
        self.db.reads += 1
        return Snap(self.path, self.db.docs.get(self.path))


class Col:
    def __init__(self, db, path):
        self.db, self.path = db, path

    def document(self, doc_id):
        return Ref(self.db, f"{self.path}/{doc_id}")

    def stream(self):
        n = self.path.count("/") + 1
        hits = [Snap(p, d) for p, d in self.db.docs.items() if p.startswith(self.path + "/") and p.count("/") == n]
        self.db.reads += max(1, len(hits))
        return iter(hits)


class Batch:
    def __init__(self, db): self.db, self.ops = db, []
    def set(self, ref, data, merge=False): self.ops.append((ref.path, data, merge))
    def commit(self):
        for path, data, merge in self.ops:
            self.db.writes += 1
            cur = self.db.docs.get(path, {}) if merge else {}
            self.db.docs[path] = deep_merge(cur, data)
        self.ops = []


def deep_merge(a, b):
    out = dict(a)
    for k, v in b.items():
        out[k] = deep_merge(out.get(k, {}), v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


class FakeDB:
    def __init__(self, docs):
        self.docs, self.reads, self.writes = dict(docs), 0, 0

    def collection(self, name):
        return Col(self, name)

    def collection_group(self, name):
        db = self
        class G:
            def stream(self_inner):
                hits = [Snap(p, d) for p, d in db.docs.items() if p.split("/")[-2] == name]
                db.reads += max(1, len(hits))
                return iter(hits)
        return G()

    def batch(self):
        return Batch(self)

    def get_all(self, refs):
        for r in refs:
            self.reads += 1
            yield Snap(r.path, self.docs.get(r.path))


DOCS = {
    "users/u1/portfolio/summary": {"available_cash": 2000.0, "total_deposited": 10000.0},
    "users/u1/manual_positions/ORCL": {"symbol": "ORCL", "shares": 10},
    "users/u1/strategies/aggressive": {"cash_in_strategy": 500.0},
    "users/u1/strategy_positions/NVDA_aggressive": {"symbol": "NVDA", "shares": 10, "strategy_key": "aggressive"},
    "users/u2/portfolio/summary": {"available_cash": 10000.0, "total_deposited": 10000.0, "history_since": "2026-11-01"},
}
PRICES = {"ORCL": 110.0, "NVDA": 150.0}


def make(docs=DOCS):
    s = PortfolioHistoryService()
    db = FakeDB(docs)
    s.set_db(db)
    return s, db


# ── snapshot job ─────────────────────────────────────────────────────────────
def test_snapshot_writes_one_point_per_user_and_since_once():
    s, db = make()
    with patch.object(svc_mod, "close_prices", AsyncMock(return_value=PRICES)) as cp:
        out = asyncio.run(s.snapshot_all(date(2026, 12, 4), check_market=False))
    assert out == {"users": 2, "symbols": 2, "priced": 2, "day": "2026-12-04"}
    cp.assert_awaited_once_with(["NVDA", "ORCL"])
    assert db.docs["users/u1/portfolio_history/2026"]["points"]["2026-12-04"] == {"v": 2000 + 1100 + 500 + 1500, "d": 10000.0}
    assert db.docs["users/u2/portfolio_history/2026"]["points"]["2026-12-04"] == {"v": 10000.0, "d": 10000.0}
    assert db.docs["users/u1/portfolio/summary"]["history_since"] == "2026-12-04"
    assert db.docs["users/u2/portfolio/summary"]["history_since"] == "2026-11-01"   # untouched
    assert db.writes == 3          # 2 points + 1 history_since
    assert db.reads == 5           # 4 collection-group reads (2 summaries counted as 2)


def test_snapshot_rerun_same_day_overwrites_and_keeps_other_days():
    s, db = make({**DOCS, "users/u1/portfolio_history/2026": {"points": {"2026-12-03": {"v": 1, "d": 1}}}})
    with patch.object(svc_mod, "close_prices", AsyncMock(return_value=PRICES)):
        asyncio.run(s.snapshot_all(date(2026, 12, 4), check_market=False))
        asyncio.run(s.snapshot_all(date(2026, 12, 4), check_market=False))
    pts = db.docs["users/u1/portfolio_history/2026"]["points"]
    assert set(pts) == {"2026-12-03", "2026-12-04"}


def test_snapshot_skips_holidays():
    s, db = make()
    with patch.object(svc_mod, "traded_today", AsyncMock(return_value=False)):
        assert asyncio.run(s.snapshot_all(date(2026, 12, 25))) == {"skipped": "market closed"}
    assert db.writes == 0


def test_traded_today_uses_spy_last_trade():
    from datetime import datetime
    ts = int(datetime(2026, 12, 4, 16, 0, tzinfo=svc_mod.ET).timestamp())
    with patch.object(svc_mod, "fetch_chart", AsyncMock(return_value={"meta": {"regularMarketTime": ts}})):
        assert asyncio.run(svc_mod.traded_today(date(2026, 12, 4))) is True
        assert asyncio.run(svc_mod.traded_today(date(2026, 12, 7))) is False
    with patch.object(svc_mod, "fetch_chart", AsyncMock(return_value=None)):
        assert asyncio.run(svc_mod.traded_today(date(2026, 12, 4))) is True   # can't tell -> record


# ── reading ──────────────────────────────────────────────────────────────────
def test_get_history_reads_only_needed_years():
    docs = {**DOCS,
            "users/u1/portfolio_history/2025": {"points": {"2025-12-31": {"v": 9950, "d": 10000}}},
            "users/u1/portfolio_history/2026": {"points": {"2026-12-03": {"v": 10600, "d": 10000}}}}
    s, db = make(docs)
    out = asyncio.run(s.get_history("u1", "1M", date(2026, 12, 4)))
    assert out == {"range": "1M", "points": [{"date": "2026-12-03", "value": 10600, "deposits": 10000}]}
    assert db.reads == 1
    db.reads = 0
    out = asyncio.run(s.get_history("u1", "ALL", date(2026, 12, 4)))
    assert [p["date"] for p in out["points"]] == ["2025-12-31", "2026-12-03"]
    assert db.reads == 2


# ── endpoint ─────────────────────────────────────────────────────────────────
def test_endpoint_validates_range_and_returns_points():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from middleware.admin_auth import require_admin
    from middleware.auth import get_current_user
    from routers import portfolio_history as r

    app = FastAPI()
    app.include_router(r.router, prefix="/api/portfolio")
    app.dependency_overrides[get_current_user] = lambda: {"uid": "u1"}
    app.dependency_overrides[require_admin] = lambda: {"uid": "admin"}
    fake = type("S", (), {})()
    fake.get_history = AsyncMock(return_value={"range": "1Y", "points": []})
    fake.snapshot_all = AsyncMock(return_value={"users": 1})
    r.history_svc = fake
    c = TestClient(app)
    assert c.get("/api/portfolio/history?range=1y").json() == {"range": "1Y", "points": []}
    fake.get_history.assert_awaited_once_with("u1", "1Y")
    assert c.get("/api/portfolio/history?range=10Y").status_code == 400
    assert c.post("/api/portfolio/history/snapshot?force=true").json() == {"users": 1}
    fake.snapshot_all.assert_awaited_once_with(check_market=False)
