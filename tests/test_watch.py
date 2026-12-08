import asyncio
import datetime as dt
import time

from nexusmarkets import company, review, watch
from nexusmarkets.db import Db, Event
from nexusmarkets.sources import market

TODAY = dt.date.today()


def test_watchlist_flow(tmp_path, monkeypatch):
    db = Db(str(tmp_path / "w.db"))
    watch.ensure(db)
    state = {"score": 50, "filings": [], "price": 100.0, "prev": 100.0}

    async def fake_review(db_, sym):
        return {"score": state["score"], "verdict": "v", "breakdown": ["+40 · x"]}

    async def fake_company(db_, sym):
        return {"quote": {"price": state["price"]}, "filings": state["filings"],
                "earnings": {"date": (TODAY + dt.timedelta(days=7)).isoformat(), "confirmed": True}}

    async def fake_chart(db_, sym, rng="2y", max_age=0, live=True):
        return {"price": state["price"], "prev_close": state["prev"], "series": [("2026-01-01", 1.0)]}
    monkeypatch.setattr(review, "review", fake_review)
    monkeypatch.setattr(company, "company", fake_company)
    monkeypatch.setattr(market, "chart", fake_chart)

    asyncio.run(watch.add(db, "acme", "test"))
    assert watch.tickers(db) == ["ACME"]
    assert watch.alerts_since(db, 0) == []  # adding doesn't alert about old news

    # Pretend yesterday's snapshot scored 50; today a lot changes.
    with db.lock, db.conn:
        db.conn.execute("UPDATE watch_scores SET day=?", ((TODAY - dt.timedelta(days=1)).isoformat(),))
    time.sleep(0.01)
    db.upsert_events([Event(id="e1", source="insider", actor="CEO", side="buy", ticker="ACME", title="CEO bought ACME", score=80)])
    state.update(score=65, price=110.0, filings=[{"form": "8-K", "filed": TODAY.isoformat(), "what": "Director or executive joined/left", "level": "watch", "url": "u"}])
    asyncio.run(watch.frequent(db, "ACME"))
    asyncio.run(watch.snapshot(db, "ACME"))
    kinds = sorted(a["kind"] for a in watch.alerts_since(db, 0))
    assert kinds == ["earnings", "filing", "move", "score", "signal"], kinds
    asyncio.run(watch.frequent(db, "ACME"))  # no repeats
    assert len(watch.alerts_since(db, 0)) == 5

    item = asyncio.run(watch.listing(db))["items"][0]
    assert item["score"] == 65 and item["score_change"] == 15 and item["since_added_pct"] == 10.0 and len(item["alerts"]) == 5
    assert watch.remove(db, "acme") and watch.tickers(db) == []
