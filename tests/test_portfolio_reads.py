"""
tests/test_portfolio_reads.py — portfolio overview must stay correct while
reading each Firestore document once. Uses a tiny in-memory fake Firestore
that counts document reads.
Run: pytest tests/test_portfolio_reads.py
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from services.portfolio_service import PortfolioService  # noqa: E402


class Doc:
    def __init__(self, store, path, counter):
        self.store, self.path, self.counter = store, path, counter
        self.id = path[-1]

    @property
    def exists(self):
        return tuple(self.path) in self.store

    def to_dict(self):
        return dict(self.store.get(tuple(self.path), {}))

    # ref API
    def collection(self, name):
        return Coll(self.store, self.path + [name], self.counter)

    def get(self):
        self.counter["reads"] += 1
        return self


class Coll:
    def __init__(self, store, path, counter, filters=()):
        self.store, self.path, self.counter, self.filters = store, path, counter, filters

    def document(self, doc_id):
        return Doc(self.store, self.path + [doc_id], self.counter)

    def where(self, field, op, value):
        assert op == "=="
        return Coll(self.store, self.path, self.counter, self.filters + ((field, value),))

    def stream(self):
        n = len(self.path)
        docs = [Doc(self.store, list(k), self.counter) for k in self.store
                if len(k) == n + 1 and list(k[:n]) == self.path]
        docs = [d for d in docs if all(d.to_dict().get(f) == v for f, v in self.filters)]
        self.counter["reads"] += max(1, len(docs))   # Firestore bills ≥1 read per query
        return iter(docs)


class FakeDB:
    def __init__(self, data):
        self.store = {tuple(k.split("/")): v for k, v in data.items()}
        self.counter = {"reads": 0}

    def collection(self, name):
        return Coll(self.store, [name], self.counter)


U = "users/u1"
DATA = {
    f"{U}/portfolio/summary": {"available_cash": 2000.0, "total_deposited": 10000.0, "agreement_accepted": True},
    f"{U}/manual_positions/ORCL": {"symbol": "ORCL", "shares": 10, "avg_buy_price": 100.0, "current_value": 1000.0},
    f"{U}/strategies/aggressive": {"allocated": 3000.0, "cash_in_strategy": 500.0},
    f"{U}/strategies/balanced": {"allocated": 2000.0, "cash_in_strategy": 200.0},
    f"{U}/strategy_positions/NVDA_aggressive": {"symbol": "NVDA", "strategy_key": "aggressive", "shares": 10, "avg_buy_price": 200.0, "current_value": 2000.0},
    f"{U}/strategy_positions/TSLA_aggressive": {"symbol": "TSLA", "strategy_key": "aggressive", "shares": 2, "avg_buy_price": 250.0, "current_value": 500.0},
    f"{U}/strategy_positions/SPY_balanced": {"symbol": "SPY", "strategy_key": "balanced", "shares": 3, "avg_buy_price": 600.0, "current_value": 1800.0},
}
PRICES = {"ORCL": 110.0, "NVDA": 210.0, "TSLA": 240.0, "SPY": 610.0}


def svc(data=DATA):
    s = PortfolioService()
    db = FakeDB(data)
    s.set_db(db)
    return s, db


def test_overview_numbers():
    s, _ = svc()
    ov = asyncio.run(s.get_overview("u1", PRICES))
    strat = ov["strategies"]
    assert [p["symbol"] for p in strat["aggressive"]["positions"]] == ["NVDA", "TSLA"] or \
           sorted(p["symbol"] for p in strat["aggressive"]["positions"]) == ["NVDA", "TSLA"]
    assert [p["symbol"] for p in strat["balanced"]["positions"]] == ["SPY"]
    assert strat["aggressive"]["allocation"]["total_value"] == 10 * 210 + 2 * 240 + 500   # 3080
    assert strat["balanced"]["allocation"]["total_value"] == 3 * 610 + 200                 # 2030
    assert strat["income"]["positions"] == [] and not strat["income"]["is_allocated"]
    assert ov["manual"]["total_value"] == 1100.0
    assert ov["summary"]["total_value"] == 2000 + 1100 + 3080 + 2030


def test_overview_reads_each_doc_once():
    s, db = svc()
    asyncio.run(s.get_overview("u1", PRICES))
    # summary 1 + manual 1 + strategies 2 + strategy positions 3 (once, not per strategy)
    assert db.counter["reads"] == 7


def test_no_strategies_skips_position_read():
    data = {k: v for k, v in DATA.items() if "/strateg" not in k}
    s, db = svc(data)
    asyncio.run(s.get_overview("u1", PRICES))
    assert db.counter["reads"] == 1 + 1 + 1     # summary, manual, empty strategies query


def test_one_strategy_reads_only_its_positions():
    s, db = svc()
    pos = asyncio.run(s.get_strategy_positions("u1", "balanced", PRICES))
    assert [p["symbol"] for p in pos] == ["SPY"]
    assert pos[0]["current_value"] == 1830.0 and pos[0]["unrealized_pnl"] == 30.0
    assert db.counter["reads"] == 1             # was 3 (whole collection)
