import datetime as dt
import os

os.environ["API_TOKEN"] = "secret"
os.environ["DB_PATH"] = ":memory:"

from fastapi.testclient import TestClient  # noqa: E402

from nexusmarkets import app as appmod, journal  # noqa: E402
from nexusmarkets.config import settings  # noqa: E402
from nexusmarkets.db import Event  # noqa: E402
from nexusmarkets.sources import market  # noqa: E402

settings.api_token = "secret"
settings.db_path = ":memory:"
for k in ("enable_congress", "enable_insiders", "enable_funds", "enable_trump"):
    setattr(settings, k, False)


def series(start: str, days: int, p0: float, step: float):
    d0 = dt.date.fromisoformat(start)
    return [((d0 + dt.timedelta(days=i)).isoformat(), p0 + step * i) for i in range(days)]


START = (dt.date.today() - dt.timedelta(days=200)).isoformat()
FAKE = {
    "SPY": series(START, 201, 100, 0.05),     # +10% over 200 days
    "ACME": series(START, 201, 20, 0.1),      # 20 -> 40
    "DUD": series(START, 201, 50, -0.1),      # 50 -> 30
}


async def fake_chart(db, sym, rng="2y", max_age=0, live=True):
    s = FAKE.get(sym)
    return {"price": s[-1][1], "series": s, "currency": "USD", "name": sym, "prev_close": s[-2][1]} if s else None



import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _fake_prices(monkeypatch):
    monkeypatch.setattr(market, "chart", fake_chart)


H = {"Authorization": "Bearer secret"}


def d(n):
    return (dt.date.fromisoformat(START) + dt.timedelta(days=n)).isoformat()


def test_fifo_matching():
    trades = [
        {"id": 1, "ticker": "ACME", "side": "buy", "qty": 10, "price": 20, "traded_on": d(0), "signal": "insider", "fees": 0},
        {"id": 2, "ticker": "ACME", "side": "buy", "qty": 10, "price": 25, "traded_on": d(50), "signal": "own", "fees": 0},
        {"id": 3, "ticker": "ACME", "side": "sell", "qty": 15, "price": 30, "traded_on": d(100), "signal": "own", "fees": 1.5},
        {"id": 4, "ticker": "DUD", "side": "sell", "qty": 1, "price": 30, "traded_on": d(100), "signal": "own", "fees": 0},
    ]
    closed, open_lots, warn = journal.match_fifo(trades)
    assert [(c["buy_id"], c["qty"]) for c in closed] == [(1, 10), (2, 5)]
    assert closed[0]["return_pct"] == 50 and closed[0]["signal"] == "insider"
    assert abs(closed[0]["pnl"] - (100 - 1.0)) < 1e-9  # 10 of the 15 sold carry 2/3 of the fee
    assert open_lots[0]["qty"] == 5 and len(warn) == 1


def test_api_end_to_end():
    with TestClient(appmod.app) as c:
        assert c.get("/api/feed").status_code == 401
        db = appmod.get_db()
        db.upsert_events([Event(id="insider:x:buy", source="insider", actor="Jane Doe", side="buy", ticker="ACME",
                                title="Jane bought ACME", amount_high=500000, disclosed_on=d(0),
                                detail={"role": "CEO"})])
        from nexusmarkets import scoring
        scoring.rescore_all(db)
        r = c.get("/api/feed", headers=H).json()
        assert r["items"][0]["since_disclosed"]["change_pct"] == 100.0
        assert r["items"][0]["t212"] is None  # no T212 key configured

        t = {"ticker": "acme", "side": "buy", "qty": 10, "price": 20, "traded_on": d(0), "signal": "insider", "event_id": "insider:x:buy"}
        assert c.post("/api/journal/trades", json=t, headers=H).status_code == 200
        c.post("/api/journal/trades", json={**t, "side": "sell", "price": 30, "traded_on": d(100)}, headers=H)
        c.post("/api/journal/trades", json={"ticker": "DUD", "side": "buy", "qty": 2, "price": 50, "traded_on": d(0), "signal": "congress"}, headers=H)
        bad = c.post("/api/journal/trades", json={**t, "qty": -1}, headers=H)
        assert bad.status_code == 422

        rep = c.get("/api/journal/report", headers=H).json()
        assert rep["closed"][0]["return_pct"] == 50.0
        assert rep["closed"][0]["days_after_signal"] == 0
        dud = rep["open"][0]
        assert dud["ticker"] == "DUD" and dud["return_pct"] == -40.0 and dud["vs_spy_pct"] < -40
        assert rep["by_signal"]["insider"]["win_rate_pct"] == 100.0
        assert any("DUD" in i for i in rep["insights"])

        stats = c.post("/api/refresh/signal_stats", headers=H).json()
        assert stats["ok"]
        ss = c.get("/api/signals/stats", headers=H).json()
        assert ss["by_source"]["insider"]["n90"] == 1 and ss["by_source"]["insider"]["avg_excess_90"] > 0

        summ = c.get("/api/summary", headers=H, params={"days": 400}).json()
        assert summ["top"][0]["ticker"] == "ACME" and "hot" in summ
