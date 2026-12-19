"""Paper runs, auto stop, risk sizing, groups, new signals and the scorecard. No network: everything is faked."""
import asyncio
import datetime as dt
import json

import pytest

from nexusmarkets import exits, extras, groups, journal, picks, portfolio, risk, scorecard
from nexusmarkets.db import Db
from nexusmarkets.scoring import Score
from nexusmarkets.sources import market

TODAY = dt.date.today()
RATES = {"EUR": 1.0, "USD": 1.25}


def series(days, start, step):
    d0 = TODAY - dt.timedelta(days=days)
    return [((d0 + dt.timedelta(days=i)).isoformat(), start + step * i) for i in range(days + 1)]


@pytest.fixture
def db(tmp_path, monkeypatch):
    d = Db(str(tmp_path / "n.db"))
    for m in (journal, portfolio, picks, groups, scorecard, exits):
        m.ensure(d)
    d.cache_put("ecb_rates", RATES)
    prices = {"AAA": 100.0, "BBB": 50.0, "SPY": 500.0}

    async def chart(db_, sym, rng="2y", max_age=0, live=True):
        p = prices.get(sym, 10.0)
        return {"price": p, "series": series(250, p * 0.8, p * 0.2 / 250)}
    monkeypatch.setattr(market, "chart", chart)
    d.prices = prices
    return d


def test_paper_fee_cash_reset(db):
    portfolio.set_paper_settings(db, 1000, "EUR")
    journal.add(db, {"ticker": "AAA", "side": "buy", "qty": 2, "price": 100, "currency": "USD", "traded_on": TODAY.isoformat(), "kind": "paper"})
    p = asyncio.run(portfolio.paper(db))
    assert p["cash"] == pytest.approx(1000 - 160 - 0.24)  # $200 = €160, 0.15% fee
    portfolio.move_cash(db, 500)
    assert asyncio.run(portfolio.paper(db))["cash"] == pytest.approx(1500 - 160.24)
    r = asyncio.run(portfolio.reset_paper(db, 2500))
    assert r["cash"] == 2500 and r["positions"] == [] and r["runs"][0]["run"] == 1
    assert len(journal.all_trades(db, "paper")) == 0 and len(journal.all_trades(db, "paper", include_archived=True)) == 1


def test_auto_stop(db):
    portfolio.set_paper_settings(db, 1000, "EUR")
    journal.add(db, {"ticker": "AAA", "side": "buy", "qty": 1, "price": 120, "currency": "USD", "traded_on": TODAY.isoformat(),
                     "kind": "paper", "stop": 105})
    asyncio.run(portfolio.auto_stop(db))  # price 100 <= stop 105
    t = journal.all_trades(db, "paper")
    assert t[-1]["side"] == "sell" and "stop-loss" in t[-1]["note"]


def test_risk_size(db, monkeypatch):
    async def paper(db_):
        return {"currency": "EUR", "total_value": 10000, "cash": 5000, "positions": []}
    monkeypatch.setattr(portfolio, "paper", paper)
    z = asyncio.run(risk.size(db, "AAA", 100, 92, "paper"))
    # 1% of 10k = 100 at risk, stop 8% away -> 1250, under the 15% (1500) cap
    assert z["value"] == 1250 and z["risk_amount"] == 100
    risk.save(db, {"risk_pct": 2})
    assert asyncio.run(risk.size(db, "AAA", 100, 92, "paper"))["value"] == 1500  # capped at 15% in one stock


def test_extras_points():
    s = Score()
    extras.earnings_points(s, [{"period": (TODAY - dt.timedelta(days=60)).isoformat(), "surprisePercent": 14}] +
                           [{"surprisePercent": 2}] * 3)
    assert s.total == 13 and "earnings_beat" in s.tags
    s = Score()
    extras.analyst_points(s, [{"strongBuy": 5, "buy": 5}, {"buy": 5, "hold": 5}, {"hold": 10}])
    assert s.total == 6 and s.tags == ["analyst_up"]
    assert extras.is_routine(["2024-03-02", "2025-03-10", "2023-07-01"], "2026-03-04")
    assert not extras.is_routine(["2025-01-02"], "2026-03-04")


def test_scorecard_judge():
    bench = series(200, 100, 0.0)
    rows = [{"day": (TODAY - dt.timedelta(days=100)).isoformat(), "style": "swing", "ticker": "AAA", "score": 70, "price": None,
             "tags": '["insider_cluster"]'}]
    out = scorecard.judge(rows, {"AAA": series(200, 100, 0.5)}, bench, 90)
    assert out[0]["full"] and out[0]["excess"] > 0


def test_groups_paper(db):
    portfolio.set_paper_settings(db, 1000, "EUR", fx_fee=False)
    db.set_kv("picks_all", json.dumps({"day": TODAY.isoformat(), "built_at": 1, "rules": picks.RULES_VERSION, "styles": {"swing": {
        "scored": [{"ticker": "AAA", "score": 80, "ok": True, "why": "", "price": 100, "sector": "Tech", "tags": ["earnings_beat"]},
                   {"ticker": "BBB", "score": 70, "ok": True, "why": "", "price": 50, "sector": "Tech", "tags": []}],
        "considered": 2, "from_screen": 2, "from_signals": 0, "screen_has_style": True}}}))
    pv = asyncio.run(groups.preview(db, {"source": "style:swing", "n": 5, "weighting": "equal", "amount": 500, "max_per_sector": 2}))
    assert [i["ticker"] for i in pv["items"]] == ["AAA", "BBB"] and pv["items"][0]["amount"] == 250
    assert [i["ticker"] for i in asyncio.run(groups.preview(db, {"source": "earnings", "n": 5}))["items"]] == ["AAA"]
    g = asyncio.run(groups.create(db, {"name": "Test", "kind": "paper", "items": pv["items"], "amount": 500}))
    d = asyncio.run(groups.detail(db, g["id"]))
    assert d["value"] == pytest.approx(500) and len(d["holdings"]) == 2
    db.prices["AAA"] = 200.0  # doubles: group drifts
    d = asyncio.run(groups.detail(db, g["id"]))
    assert d["drift_pct"] > 10
    pl = asyncio.run(groups.plan(db, g["id"], "rebalance"))
    assert {o["ticker"]: o["side"] for o in pl["orders"]} == {"AAA": "sell", "BBB": "buy"}
    with pytest.raises(groups.GroupError):
        asyncio.run(groups.execute_paper(db, g["id"], [{"ticker": "AAA", "side": "buy", "shares": 100, "amount": 99999, "price": 200}]))


def test_scan_universe_and_schedule(db, monkeypatch):
    from nexusmarkets import screen
    db.replace_t212([{"symbol": "AAA", "ticker": "AAA_US_EQ", "type": "STOCK", "currency": "USD"},
                     {"symbol": "VOD", "ticker": "VODl_EQ", "type": "STOCK", "currency": "GBX"},
                     {"symbol": "THIN", "ticker": "THIN_US_EQ", "type": "STOCK", "currency": "USD"}])

    async def listed(db_):
        return [{"symbol": "AAA", "cap": 1e9, "price": 20, "dollar_volume": 5e6},
                {"symbol": "THIN", "cap": 5e7, "price": 1, "dollar_volume": 5e4},
                {"symbol": "OTHER", "cap": 1e9, "price": 20, "dollar_volume": 5e6}]
    monkeypatch.setattr(screen, "_all_listed", listed)
    assert [u["symbol"] for u in asyncio.run(screen.us_universe(db))] == ["AAA"]
    db.set_kv("scan_ready_by", "08:00")
    tzi = screen.tz()
    at_1am = dt.datetime.combine(TODAY, dt.time(1, 0), tzi)
    assert screen.next_start(db, at_1am).hour == 3
    db.set_kv("screen_json", json.dumps({"day": TODAY.isoformat(), "v": screen.SCAN_VERSION}))
    assert screen.next_start(db, dt.datetime.combine(TODAY, dt.time(9, 0), tzi)).date() == TODAY + dt.timedelta(days=1)
