import asyncio
import datetime as dt
import json
import time

import pytest
from fastapi.testclient import TestClient

from nexusmarkets import company, exits, journal, orders, picks, portfolio, review, risk
from nexusmarkets.config import settings
from nexusmarkets.db import Db
from nexusmarkets.sources import market

TODAY = dt.date.today()


def ago(n):
    return (TODAY - dt.timedelta(days=n)).isoformat()


def days(closes):
    return [(ago(len(closes) - 1 - i), float(c)) for i, c in enumerate(closes)]


def facts(**kw):
    return {"style": "swing", "entry": 100.0, "price": 103.0, "opened": ago(10), "stop": 92.0, "target": 116.0, **kw}


def codes(v):
    return {r["code"] for r in v["reasons"]}


def test_hold_stop_and_target():
    assert exits.judge(facts())["action"] == "hold"
    assert exits.judge(facts(price=91))["action"] == "sell"
    v = exits.judge(facts(price=117))
    assert v["action"] == "profit" and codes(v) == {"target"}
    assert exits.judge(facts(price=106, stop=107))["action"] == "profit"  # a stop raised above the buy price locks in a gain
    assert exits.judge(facts(price=None))["action"] == "unknown"


def test_profit_slipping_away():
    s = days([100, 104, 110, 115, 112, 105])
    v = exits.judge(facts(price=105, opened=ago(5), series=s))
    assert v["action"] == "profit" and codes(v) == {"trail"} and v["peak_pct"] == 15
    # A high from before you bought doesn't count.
    assert exits.judge(facts(price=105, opened=ago(0), series=s))["action"] == "hold"


def test_time_limits_follow_the_style():
    assert codes(exits.judge(facts(opened=ago(60)))) == {"time"}
    assert exits.judge(facts(opened=ago(60), price=112))["action"] == "hold"  # past its time but doing well: mentioned, not a sell
    assert exits.judge(facts(opened=ago(60), style="growth"))["action"] == "hold"
    assert exits.judge(facts(opened=ago(22), style="spec", stop=80, target=160))["label"] == "Take profit"
    v = exits.judge(facts(opened=ago(900), style="quality", stop=None, target=None, price=160))
    assert v["action"] == "hold" and not v["reasons"]


def test_softer_signs_add_up():
    weak = dict(series=days([110] * 59 + [101]), price=101, opened=ago(3), score=35)  # below trend, weak score
    assert exits.judge(facts(**weak, entry=102, first_score=60))["action"] == "watch"
    e = {"date": (TODAY + dt.timedelta(days=1)).isoformat(), "confirmed": True}
    assert exits.judge(facts(**weak, entry=102, earnings=e))["action"] == "sell"


def test_filing_only_counts_after_the_buy():
    f = {"level": "warn", "what": "Delisting notice", "filed": ago(20)}
    assert exits.judge(facts(filings=[f]))["action"] == "hold"
    assert exits.judge(facts(price=120, filings=[{**f, "filed": ago(2)}]))["action"] == "sell"


def test_rsi():
    assert exits.rsi([1, 2]) is None
    assert exits.rsi(list(range(1, 40))) == 100
    assert 45 < exits.rsi([10, 11] * 30) < 55


@pytest.fixture
def world(tmp_path, monkeypatch):
    db = Db(str(tmp_path / "x.db"))
    for m in (journal, portfolio, picks, orders, exits):
        m.ensure(db)
    w = {"db": db, "price": {"ACME": 103.0, "SPY": 500.0}, "score": 60, "filings": [], "series": {}}

    async def chart(db_, sym, rng="2y", max_age=0, live=True):
        p = w["price"].get(sym)
        return {"price": p, "prev_close": p, "series": w["series"].get(sym, []), "quote_only": False} if p else None

    async def rv(db_, sym, style=None):
        return {"score": w["score"]}

    async def co(db_, sym):
        out = {"filings": w["filings"]}
        db_.cache_put(f"company:{sym}", out)
        return out

    async def weather(db_):
        return {"state": "up"}
    monkeypatch.setattr(market, "chart", chart)
    monkeypatch.setattr(review, "review", rv)
    monkeypatch.setattr(company, "company", co)
    monkeypatch.setattr(risk, "weather", weather)
    monkeypatch.setattr(settings, "t212_key", "")
    db.cache_put("ecb_rates", {"EUR": 1.0, "USD": 1.0})
    return w


def buy(db, sym="ACME", price=100.0, day=5, **kw):
    journal.add(db, {"ticker": sym, "side": "buy", "qty": 10, "price": price, "currency": "USD", "traded_on": ago(day), "kind": "paper", **kw})


def sweep(db):
    asyncio.run(exits.run(db))
    return [a["title"] for a in exits.alerts_since(db, 0)]


def test_alerts_once_then_again_for_a_new_reason(world):
    db = world["db"]
    buy(db)
    assert sweep(db) == []
    world["price"]["ACME"] = 91.0  # automatic swing stop is 92
    assert sweep(db) == ["Time to sell: ACME (paper), -9.0%"]
    world["price"]["ACME"] = 93.0
    sweep(db)
    world["price"]["ACME"] = 91.0
    assert len(sweep(db)) == 1  # hovering around the stop doesn't repeat it
    world["filings"] = [{"level": "warn", "what": "Restatement", "filed": TODAY.isoformat()}]
    assert len(sweep(db)) == 2


def test_keep_holding_quiets_only_those_reasons(world):
    db = world["db"]
    buy(db)
    world["price"]["ACME"] = 91.0
    sweep(db)
    asyncio.run(exits.keep(db, "paper", "ACME"))
    assert asyncio.run(exits.check(db))["items"][0]["kept"]
    with db.lock, db.conn:
        db.conn.execute("UPDATE exit_state SET alerted='{}'")  # three days later
    assert len(sweep(db)) == 1
    world["filings"] = [{"level": "warn", "what": "Restatement", "filed": TODAY.isoformat()}]
    assert len(sweep(db)) == 2
    assert not asyncio.run(exits.check(db))["items"][0]["kept"]


def test_paper_auto_sell_gives_one_alert(world):
    db = world["db"]
    buy(db, stop=95.0, target=120.0)
    world["price"]["ACME"] = 94.0
    assert sweep(db) == []  # it sells itself
    asyncio.run(portfolio.auto_stop(db))
    assert sweep(db) == ["Sold: ACME (paper), -6.0%"]
    assert asyncio.run(exits.check(db))["items"] == [] and exits._state(db, "paper", "ACME") is None


def test_old_stop_does_not_sell_a_new_trade(world):
    db = world["db"]
    buy(db, day=30, stop=95.0)
    journal.add(db, {"ticker": "ACME", "side": "sell", "qty": 10, "price": 110, "currency": "USD", "traded_on": ago(20), "kind": "paper"})
    buy(db, price=80.0, day=2)
    world["price"]["ACME"] = 82.0
    asyncio.run(portfolio.auto_stop(db))
    assert len(journal.all_trades(db, "paper")) == 3
    assert asyncio.run(portfolio.paper(db))["positions"][0]["stop"] is None


def test_plan_changes_and_style_guess(world):
    db = world["db"]
    with db.lock, db.conn:
        db.conn.execute("INSERT INTO pick_log(day,style,ticker,score,price) VALUES(?,?,?,?,?)", (ago(6), "spec", "ACME", 72, 99))
    buy(db)
    it = asyncio.run(exits.check(db))["items"][0]
    assert (it["style"], it["style_from"], it["first_score"], it["stop"]) == ("spec", "pick", 72, 80.0)
    asyncio.run(exits.set_plan(db, "paper", "acme", {"style": "swing", "stop": 98.0, "target": 0}))
    it = asyncio.run(exits.check(db))["items"][0]
    assert (it["style"], it["stop"], it["stop_from"], it["target"]) == ("swing", 98.0, "you", None)
    assert journal.all_trades(db, "paper")[0]["stop"] == 98.0 and it["auto_sell"] == ["stop"]
    for bad in ({"stop": 104.0}, {"target": 101.0}):
        with pytest.raises(exits.ExitError):
            asyncio.run(exits.set_plan(db, "paper", "ACME", bad))
    with pytest.raises(exits.ExitError):
        asyncio.run(exits.set_plan(db, "paper", "NOPE", {"stop": 1.0}))


def test_split_is_flagged_not_called_a_loss(world):
    db = world["db"]
    buy(db)
    world["price"]["ACME"], world["series"]["ACME"] = 98.0, days([50] * 10)
    it = asyncio.run(exits.check(db))["items"][0]
    assert it["action"] == "watch" and "mismatch" in codes(it)


def test_real_positions(world, monkeypatch):
    db = world["db"]
    monkeypatch.setattr(settings, "t212_key", "k")
    acct = {"total_value": 1000, "positions": [
        {"ticker": "ACME", "quantity": 2, "average_price": 100, "current_price": 103, "price_currency": "USD", "opened": ago(4)},
        {"ticker": "VOD", "quantity": 50, "average_price": 80, "current_price": 60, "price_currency": "GBX", "opened": ago(4)},
        {"ticker": "TWIN", "quantity": 1, "average_price": 10, "current_price": 10, "price_currency": "USD"}]}
    world["price"].update(VOD=9.0, TWIN=300.0)  # other listings with the same ticker

    async def real(db_):
        return acct

    async def pending(db_):
        return [{"ticker": "ACME", "type": "STOP", "side": "SELL", "quantity": -2, "stop_price": 97.0}]
    monkeypatch.setattr(portfolio, "real", real)
    monkeypatch.setattr(orders, "pending", pending)
    titles = sweep(db)
    items = {x["ticker"]: x for x in asyncio.run(exits.check(db))["items"]}
    assert (items["ACME"]["stop"], items["ACME"]["stop_from"], items["ACME"]["action"]) == (97.0, "t212", "hold")
    assert items["VOD"]["action"] == "sell" and items["VOD"]["score"] is None and items["VOD"]["return_pct"] == -25
    assert items["TWIN"]["action"] == "hold" and items["TWIN"]["price"] == 10
    assert titles == ["Time to sell: VOD, -25.0%"]
    # T212 not answering must not wipe the plans.
    acct = {"error": "Trading 212 asked us to slow down."}
    asyncio.run(exits.run(db))
    assert exits._state(db, "real", "ACME") and asyncio.run(exits.check(db))["errors"]


def test_old_alerts_are_not_replayed(world):
    db = world["db"]
    exits.alert(db, "paper", "ACME", "sell", "t", "x", 1.0)
    with db.lock, db.conn:
        db.conn.execute("UPDATE exit_alerts SET at=?", (time.time() - 2 * 86400,))
    assert exits.alerts_since(db, 0) == []


def test_api(world, monkeypatch):
    from nexusmarkets import app as appmod
    db = world["db"]
    buy(db)
    monkeypatch.setattr(appmod, "db", db)
    monkeypatch.setattr(settings, "api_token", "")
    c = TestClient(appmod.app)  # no lifespan: no background jobs
    r = c.get("/api/exits").json()
    assert r["items"][0]["ticker"] == "ACME" and r["items"][0]["label"] == "Hold"
    assert c.put("/api/exits/paper/ACME", json={"stop": 99}).json()["items"][0]["stop"] == 99
    assert c.put("/api/exits/paper/ACME", json={"stop": None}).json()["items"][0]["stop_from"] == "auto"
    assert c.put("/api/exits/paper/ACME", json={"stop": 500}).status_code == 400
    assert c.post("/api/exits/paper/ACME/keep").status_code == 200
    assert c.post("/api/exits/real/ACME/keep").status_code == 400
    assert c.get("/api/exits/alerts").json()["alerts"] == []
    json.dumps(r)
