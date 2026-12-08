import asyncio
import datetime as dt

from nexusmarkets import company, picks, review
from nexusmarkets.db import Db, Event
from nexusmarkets.sources import market

TODAY = dt.date.today()


def series(days, start, step):
    d0 = TODAY - dt.timedelta(days=days)
    return [((d0 + dt.timedelta(days=i)).isoformat(), start + step * i) for i in range(days + 1)]


def test_picks_filter_rank_and_track(tmp_path, monkeypatch):
    db = Db(str(tmp_path / "p.db"))
    picks.ensure(db)
    today = TODAY.isoformat()
    for i, t in enumerate(["GOOD", "CHEAP", "EARN", "MEH", "BEST"]):
        db.upsert_events([Event(id=f"e{i}", source="insider", actor="A", side="buy", ticker=t, title="t", disclosed_on=today, score=80 - i)])
    scores = {"GOOD": 70, "CHEAP": 90, "EARN": 85, "MEH": 50, "BEST": 75}

    async def fake_review(db_, sym):
        return {"score": scores[sym], "verdict": "v", "name": sym, "breakdown": ["+40 · Starting point (neutral)", "+18 · x"]}

    async def fake_company(db_, sym):
        return {"quote": {"price": 3.0 if sym == "CHEAP" else 50.0}, "t212": {"available": True}, "filings": [],
                "earnings": {"date": (TODAY + dt.timedelta(days=3)).isoformat()} if sym == "EARN" else {}}
    monkeypatch.setattr(review, "review", fake_review)
    monkeypatch.setattr(company, "company", fake_company)
    out = asyncio.run(picks.build(db))
    assert [p["ticker"] for p in out["picks"]] == ["BEST", "GOOD"]
    why = {r["ticker"]: r["why"] for r in out["rejected"]}
    assert why["CHEAP"] == "under $5" and why["EARN"].startswith("results in") and why["MEH"].startswith("score 50")
    assert out["picks"][0]["reasons"] == ["+18 · x"]

    async def fake_chart(db_, sym, rng="2y", max_age=0, live=True):
        s = series(30, 100, 1.0 if sym != "SPY" else 0.1)
        return {"price": s[-1][1], "series": s}
    monkeypatch.setattr(market, "chart", fake_chart)
    with db.lock, db.conn:
        db.conn.execute("UPDATE picks SET day=?", ((TODAY - dt.timedelta(days=10)).isoformat(),))
    h = asyncio.run(picks.history(db))
    assert h["judged"] == 2 and h["beat_spy"] == 2 and h["avg_return_pct"] > h["avg_spy_pct"]
