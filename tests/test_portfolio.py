import asyncio
import datetime as dt

from nexusmarkets import journal, portfolio
from nexusmarkets.db import Db
from nexusmarkets.sources import market

TODAY = dt.date.today()

ECB_XML = """<?xml version="1.0"?><gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01" xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">
<Cube><Cube time="2026-12-08"><Cube currency="USD" rate="1.25"/><Cube currency="GBP" rate="0.85"/></Cube></Cube></gesmes:Envelope>"""


def test_fx():
    r = portfolio.parse_ecb(ECB_XML)
    assert r["USD"] == 1.25 and r["EUR"] == 1.0
    assert portfolio.convert(125, "USD", "EUR", r) == 100
    assert round(portfolio.convert(100, "EUR", "GBP", r), 2) == 85
    assert portfolio.convert(1000, "GBX", "GBP", r) == 10
    assert portfolio.convert(1, "JPY", "EUR", r) is None


def test_paper_portfolio(tmp_path, monkeypatch):
    db = Db(str(tmp_path / "p.db"))
    journal.ensure(db)
    portfolio.ensure(db)
    db.cache_put("ecb_rates", portfolio.parse_ecb(ECB_XML))
    d = (TODAY - dt.timedelta(days=5)).isoformat()
    journal.add(db, {"ticker": "X", "side": "buy", "qty": 10, "price": 50, "currency": "USD", "traded_on": d, "kind": "paper"})
    journal.add(db, {"ticker": "X", "side": "buy", "qty": 99, "price": 50, "currency": "USD", "traded_on": d, "kind": "real"})  # ignored

    async def fake_chart(db_, sym, rng="2y", max_age=0, live=True):
        return {"price": 75.0, "series": []}
    monkeypatch.setattr(market, "chart", fake_chart)
    portfolio.set_paper_settings(db, 1000, "EUR", fx_fee=False)
    p = asyncio.run(portfolio.paper(db))
    # bought $500 = €400; now worth $750 = €600; cash 1000-400 = 600; total 1200
    assert p["cash"] == 600 and p["invested_value"] == 600 and p["total_value"] == 1200 and p["total_return_pct"] == 20
    assert p["positions"][0]["profit_loss"] == 200 and p["history"][-1]["value"] == 1200


def test_real_shape(tmp_path):
    db = Db(str(tmp_path / "r.db"))
    portfolio.ensure(db)
    db.replace_t212([{"symbol": "ABTC", "ticker": "KERN_US_EQ"}])
    summary = {"currency": "EUR", "totalValue": 1500.0, "cash": {"availableToTrade": 300.0},
               "investments": {"currentValue": 1200.0, "totalCost": 1000.0, "unrealizedProfitLoss": 200.0, "realizedProfitLoss": 15.0}}
    positions = [{"instrument": {"ticker": "KERN_US_EQ", "name": "American Bitcoin", "currency": "USD"}, "quantity": 100,
                  "averagePricePaid": 5.0, "currentPrice": 6.0, "walletImpact": {"currentValue": 520.0, "totalCost": 430.0, "unrealizedProfitLoss": 90.0}},
                 {"instrument": {"ticker": "AAPL_US_EQ", "currency": "USD"}, "quantity": 2, "walletImpact": {"currentValue": 680.0, "totalCost": 570.0}}]
    out = portfolio.shape_real(db, summary, positions)
    assert [p["ticker"] for p in out["positions"]] == ["AAPL", "ABTC"]  # legacy T212 id mapped, sorted by value
    assert out["total_value"] == 1500 and out["unrealized_pl"] == 200 and out["history"][-1]["value"] == 1500


def test_paper_does_not_wait_for_a_slow_stock(tmp_path, monkeypatch):
    db = Db(str(tmp_path / "s.db"))
    journal.ensure(db)
    portfolio.ensure(db)
    db.cache_put("ecb_rates", portfolio.parse_ecb(ECB_XML))
    d = (TODAY - dt.timedelta(days=5)).isoformat()
    for t in ("FAST", "SLOW", "BROKE"):
        journal.add(db, {"ticker": t, "side": "buy", "qty": 1, "price": 10, "currency": "EUR", "traded_on": d, "kind": "paper"})
    db.cache_put("live:SLOW", {"price": 12.0})  # last known price from an earlier look

    async def fake_chart(db_, sym, rng="2y", max_age=0, live=True):
        if sym == "SLOW":
            await asyncio.sleep(5)
        if sym == "BROKE":
            raise RuntimeError("source down")
        return {"price": 11.0, "series": []}
    monkeypatch.setattr(market, "chart", fake_chart)
    monkeypatch.setattr(portfolio, "PRICE_BUDGET", 0.3)
    portfolio.set_paper_settings(db, 1000, "EUR", fx_fee=False)

    async def run():
        start = asyncio.get_running_loop().time()
        p = await portfolio.paper(db)
        return p, asyncio.get_running_loop().time() - start
    p, took = asyncio.run(run())
    assert took < 2
    pos = {x["ticker"]: x for x in p["positions"]}
    assert pos["FAST"]["current_price"] == 11.0 and not pos["FAST"]["price_stale"]
    assert pos["SLOW"]["current_price"] == 12.0 and pos["SLOW"]["price_stale"]
    assert pos["BROKE"]["current_price"] is None and pos["BROKE"]["value"] is None and pos["BROKE"]["cost"] == 10
    assert "SLOW" in p["note"] and p["total_value"] == round(1000 - 30 + 11 + 12 + 10, 2)
