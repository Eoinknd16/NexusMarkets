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


def test_interval_due_rules():
    U = dt.timezone.utc
    wed_14 = dt.datetime(2026, 12, 9, 14, 5, tzinfo=U)  # a Wednesday
    an_hour_ago = {"day": "2026-12-09", "built_at": (wed_14 - dt.timedelta(minutes=62)).timestamp()}
    assert picks.is_due(wed_14, "hourly", an_hour_ago)
    assert not picks.is_due(wed_14, "4h", an_hour_ago)
    assert not picks.is_due(dt.datetime(2026, 12, 12, 15, 0, tzinfo=U), "hourly", {})  # Saturday: market shut
    assert not picks.is_due(dt.datetime(2026, 12, 9, 22, 0, tzinfo=U), "hourly", {})  # after the close
    assert not picks.is_due(wed_14, "daily", an_hour_ago)  # already built today
    assert picks.is_due(wed_14, "daily", {"day": "2026-12-08", "built_at": 1})
    mon_12 = dt.datetime(2026, 12, 14, 12, 10, tzinfo=U)
    assert picks.is_due(mon_12, "weekly", {"built_at": (mon_12 - dt.timedelta(days=7)).timestamp()})
    assert not picks.is_due(wed_14, "weekly", {"built_at": (wed_14 - dt.timedelta(days=2)).timestamp()})
    nxt = picks.next_run(dt.datetime(2026, 12, 9, 21, 30, tzinfo=U), "hourly", {})
    assert dt.datetime.fromtimestamp(nxt, U).hour == 13


def test_screen_score_and_candidates(tmp_path, monkeypatch):
    from nexusmarkets import screen
    good = {"26WeekPriceReturnDaily": 30, "52WeekPriceReturnDaily": 45, "revenueGrowthTTMYoy": 25, "epsGrowthTTMYoy": 30,
            "netProfitMarginTTM": 22, "roeTTM": 25, "peTTM": 18, "marketCapitalization": 50000}
    bad = {"26WeekPriceReturnDaily": -40, "revenueGrowthTTMYoy": -20, "netProfitMarginTTM": -10, "peTTM": None,
           "totalDebt/totalEquityQuarterly": 4, "marketCapitalization": 2000}
    sg, why = screen.screen_score(good)
    sb, _ = screen.screen_score(bad)
    assert sg == 40 + 7 + 4 + 6 + 4 + 5 + 3 + 3 and sb == 40 - 7 - 5 - 8 - 4
    assert all(w[0] in "+−" for w in why)

    db = Db(str(tmp_path / "s.db"))
    picks.ensure(db)
    db.set_kv("screen_json", '{"day": "x", "top": [{"ticker": "SCRN", "score": 72}]}')
    db.upsert_events([Event(id="e1", source="insider", actor="A", side="buy", ticker="SIG", title="t", disclosed_on=TODAY.isoformat(), score=70)])

    async def fake_review(db_, sym):
        return {"score": 65, "verdict": "v", "name": sym, "breakdown": []}

    async def fake_company(db_, sym):
        return {"quote": {"price": 50.0}, "t212": None, "filings": [], "earnings": {}}
    monkeypatch.setattr(review, "review", fake_review)
    monkeypatch.setattr(company, "company", fake_company)
    out = asyncio.run(picks.build(db))
    assert {p["ticker"]: p["origin"] for p in out["picks"]} == {"SIG": "signal", "SCRN": "screen"}
    assert out["used_screen"] and out["from_screen"] == 1
