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

    async def fake_review(db_, sym, style=None):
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
    db.set_kv("screen_json", '{"day": "x", "tops": {"swing": [{"ticker": "SCRN", "swing": {"score": 72, "reasons": []}}]}}')
    db.upsert_events([Event(id="e1", source="insider", actor="A", side="buy", ticker="SIG", title="t", disclosed_on=TODAY.isoformat(), score=70)])

    async def fake_review(db_, sym, style=None):
        return {"score": 65, "verdict": "v", "name": sym, "breakdown": []}

    async def fake_company(db_, sym):
        return {"quote": {"price": 50.0}, "t212": None, "filings": [], "earnings": {}}
    monkeypatch.setattr(review, "review", fake_review)
    monkeypatch.setattr(company, "company", fake_company)
    out = asyncio.run(picks.build(db))
    assert {p["ticker"]: p["origin"] for p in out["picks"]} == {"SIG": "signal", "SCRN": "screen"}
    assert out["used_screen"] and out["from_screen"] == 1


def test_swing_style_prefers_movers_and_plans():
    from nexusmarkets import screen
    mover = {"13WeekPriceReturnDaily": 35, "priceRelativeToS&P50013Week": 25, "5DayPriceReturnDaily": 5, "52WeekHigh": 50,
             "10DayAverageTradingVolume": 3.0, "3MonthAverageTradingVolume": 1.5, "beta": 1.6, "revenueGrowthTTMYoy": 40,
             "marketCapitalization": 4000}
    steady = {"13WeekPriceReturnDaily": 3, "26WeekPriceReturnDaily": 8, "netProfitMarginTTM": 30, "roeTTM": 40, "peTTM": 18,
              "revenueGrowthTTMYoy": 8, "beta": 0.6, "marketCapitalization": 900000, "52WeekHigh": 200}
    sw_mover, _ = screen.screen_score(mover, "swing", 49.0)
    sw_steady, _ = screen.screen_score(steady, "swing", 150.0)
    q_steady, _ = screen.screen_score(steady, "quality")
    q_mover, _ = screen.screen_score(mover, "quality")
    assert sw_mover > 80 and sw_steady < 40      # swing likes the mover, not the giant
    assert q_steady > q_mover                     # long-term likes the steady giant
    p = picks.plan("swing", 100.0, 2.0)
    assert p["stop"] == 90.0 and p["target"] == 120.0 and "weeks" in p["horizon"]
    assert picks.plan("quality", 100.0, 1.0)["stop"] is None


def test_parse_screener():
    from nexusmarkets import screen
    rows = screen.parse_screener({"data": {"rows": [
        {"symbol": "ABC", "name": "Abc", "lastsale": "$12.50", "marketCap": "1,500,000,000", "volume": "900000", "sector": "Tech"},
        {"symbol": "TINY", "lastsale": "$9", "marketCap": "50000000", "volume": "900000"},
        {"symbol": "PEN", "lastsale": "$1.20", "marketCap": "900000000", "volume": "9000000"},
        {"symbol": "XYZ^A", "lastsale": "$25", "marketCap": "9000000000", "volume": "900000"}]}})
    assert [r["symbol"] for r in rows] == ["ABC"] and rows[0]["price"] == 12.5


def test_stale_list_is_rebuilt(tmp_path, monkeypatch):
    import asyncio, json, datetime as dt
    from nexusmarkets import picks
    from nexusmarkets.db import Db
    db = Db(str(tmp_path / "s.db"))
    picks.ensure(db)
    built = []

    async def fake_build(db_, day=None):
        built.append(day)
        return {}
    monkeypatch.setattr(picks, "build", fake_build)
    db.set_kv("picks_interval", "daily")
    today = dt.date.today().isoformat()
    scored = [{"ticker": "MU", "score": 70, "ok": True, "why": "", "name": "Micron", "verdict": "v", "origin": "screen",
               "price": 600, "plan": None, "reasons": []},
              {"ticker": "LOW", "score": 55, "ok": True, "why": "", "name": "L", "verdict": "v", "origin": "screen",
               "price": 10, "plan": None, "reasons": []}]
    part = {"scored": scored, "considered": 2, "from_screen": 2, "from_signals": 0, "screen_has_style": True}
    db.set_kv("picks_all", json.dumps({"day": today, "built_at": 1, "rules": picks.RULES_VERSION, "styles": {"swing": part}}))
    asyncio.run(picks.daily_job(db))
    assert built == []  # up to date
    v = picks.view(db)
    assert [p["ticker"] for p in v["picks"]] == ["MU"] and v["rejected"][0]["why"] == "score 55 under 60"
    assert picks.todays_pick(db, "mu")["score"] == 70
    db.set_kv("picks_min_score", "50")
    assert len(picks.view(db)["picks"]) == 2  # changing the bar is instant, no rebuild
    db.set_kv("picks_style", "growth")
    asyncio.run(picks.daily_job(db))
    assert len(built) == 1  # no saved list for that style: rebuilt


def test_spec_style_scores_jumpy_small_caps():
    from nexusmarkets import screen
    jumpy = {"10DayAverageTradingVolume": 3e6, "3MonthAverageTradingVolume": 1e6, "5DayPriceReturnDaily": 12,
             "13WeekPriceReturnDaily": 60, "beta": 2.6, "marketCapitalization": 900, "52WeekHigh": 10, "revenueGrowthTTMYoy": 80}
    giant = {"beta": 0.8, "marketCapitalization": 900_000, "5DayPriceReturnDaily": 1}
    hi, _ = screen.screen_score(jumpy, "spec", 9.6)
    lo, _ = screen.screen_score(giant, "spec", 100)
    assert hi >= 85 and lo <= 30
    from nexusmarkets import picks
    assert picks.plan("spec", 10, 2.5)["stop"] == 8.0 and picks.plan("spec", 0.75, 3)["target"] == 1.2
    rows = [{"symbol": "PENY", "cap": 8e7, "price": 1.2, "dollar_volume": 3e6},
            {"symbol": "BIG", "cap": 5e11, "price": 200, "dollar_volume": 9e9},
            {"symbol": "DEAD", "cap": 5e7, "price": 0.9, "dollar_volume": 2e5}]
    assert [r["symbol"] for r in screen.small_pool(rows)] == ["PENY"]
    ok, _ = picks.passes({"score": 80}, {"quote": {"price": 1.2}, "market_cap": 8e7}, 60, "spec")
    bad, why = picks.passes({"score": 80}, {"quote": {"price": 300}, "market_cap": 5e11}, 60, "spec")
    assert ok and not bad and "too big" in why


def test_track_record_never_waits(tmp_path, monkeypatch):
    import asyncio as aio
    import json as js
    from nexusmarkets import app as appmod, picks as pm
    from nexusmarkets.db import Db
    d = Db(str(tmp_path / "t.db"))
    pm.ensure(d)
    calls = []

    async def slow(db_):
        calls.append(1)
        await aio.sleep(0.2)
        return {"history": [], "judged": 3, "beat_spy": 2}
    monkeypatch.setattr(pm, "history", slow)
    monkeypatch.setattr(appmod, "_track_task", None)

    async def run():
        first = appmod.picks_track(d)
        again = appmod.picks_track(d)  # still working: no second lookup
        await aio.sleep(0.4)
        return first, again, appmod.picks_track(d)
    first, again, done = aio.run(run())
    assert first["pending"] and again["pending"] and len(calls) == 1
    assert done["judged"] == 3 and js.loads(d.get_kv("picks_track_json"))["beat_spy"] == 2
