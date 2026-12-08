import asyncio
import datetime as dt

from nexusmarkets import company, enrich, journal, review
from nexusmarkets.db import Db, Event
from nexusmarkets.sources import market

TODAY = dt.date.today()


def series(days, start, step):
    d0 = TODAY - dt.timedelta(days=days)
    return [((d0 + dt.timedelta(days=i)).isoformat(), start + step * i) for i in range(days + 1)]


def test_track_record_uses_split_adjusted_history():
    s = series(400, 100, -0.2)  # falling stock
    bench = series(400, 100, 0.05)
    buys = [{"symbol": "X", "date": (TODAY - dt.timedelta(days=300)).isoformat()},
            {"symbol": "X", "date": (TODAY - dt.timedelta(days=200)).isoformat()},
            {"symbol": "X", "date": (TODAY - dt.timedelta(days=10)).isoformat()}]  # too recent to judge
    tr = enrich.track_from_buys(buys, {"X": s}, bench, TODAY.isoformat())
    assert tr["buys"] == 2 and tr["avg_90d_pct"] < 0 and tr["avg_excess_90d_pct"] < tr["avg_90d_pct"]


def test_reverse_split_detection():
    d = lambda n: (TODAY - dt.timedelta(days=n)).isoformat()  # noqa: E731
    rows = [{"end": d(300), "val": 300e6}, {"end": d(200), "val": 20e6}, {"end": d(100), "val": 21e6}]
    assert company.reverse_split(rows) == d(200)
    assert company.reverse_split([{"end": d(300), "val": 300e6}, {"end": d(100), "val": 290e6}]) is None


def test_review_scores_any_ticker(tmp_path, monkeypatch):
    db = Db(str(tmp_path / "r.db"))

    async def fake_company(db_, sym):
        return {"name": "Acme", "price_stats": {"change_3m_pct": 25, "volatility_pct": 30}, "pe_ratio": 12,
                "fundamentals": {"net_income_ttm": 5e6}, "earnings": {}, "filings": [], "t212": {"available": True}}

    async def fake_health(db_, sym):
        return {"net_income_ttm": 5e6, "from_peak_5y_pct": -10, "price": 40.0}
    monkeypatch.setattr(company, "company", fake_company)
    monkeypatch.setattr(company, "health", fake_health)
    today = TODAY.isoformat()
    db.upsert_events([Event(id=f"i{n}", source="insider", actor=a, side="buy", ticker="ACME", title="t", amount_high=500000,
                            disclosed_on=today, detail={"role": r}) for n, (a, r) in enumerate([("A", "CEO"), ("B", "Director")])])
    out = asyncio.run(review.review(db, "acme"))
    assert out["score"] == 40 + 18 + 8 + 4 + 3 and out["verdict"].startswith("Strong")
    assert out["breakdown"][0].startswith("+40")
    out2 = asyncio.run(review.review(db, "ZZZ"))
    assert out2["score"] == 40 + 4 + 3


def test_paper_and_real_kept_apart(tmp_path, monkeypatch):
    db = Db(str(tmp_path / "j.db"))
    journal.ensure(db)
    d = (TODAY - dt.timedelta(days=20)).isoformat()
    journal.add(db, {"ticker": "X", "side": "buy", "qty": 10, "price": 10, "traded_on": d, "kind": "real"})
    journal.add(db, {"ticker": "X", "side": "sell", "qty": 10, "price": 12, "traded_on": TODAY.isoformat(), "kind": "paper"})
    closed, open_lots, warn = journal.match_fifo(journal.all_trades(db))
    assert not closed and open_lots[0]["kind"] == "real" and len(warn) == 1  # the paper sell can't close the real buy
    assert len(journal.all_trades(db, "paper")) == 1

    async def fake_chart(db_, sym, rng="2y", max_age=0, live=True):
        return {"price": 13.0 if sym == "X" else 101.0, "series": series(30, 10, 0.1) if sym == "X" else series(30, 100, 0.03)}
    monkeypatch.setattr(market, "chart", fake_chart)
    journal.add_skip(db, {"ticker": "X", "decided_on": (TODAY - dt.timedelta(days=20)).isoformat(), "price": 11})
    rep = asyncio.run(journal.skips_report(db))
    assert rep["skips"][0]["verdict"] != "Too early to tell" and rep["judged"] == 1


def test_old_database_gets_kind_column(tmp_path):
    db = Db(str(tmp_path / "o.db"))
    with db.conn:
        db.conn.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY, ticker TEXT, side TEXT, qty REAL, price REAL, currency TEXT,"
                        " fees REAL, traded_on TEXT, signal TEXT, event_id TEXT, note TEXT, created_at REAL)")
        db.conn.execute("INSERT INTO trades VALUES (1,'X','buy',1,1,'USD',0,'2026-01-01','own',NULL,NULL,0)")
    journal.ensure(db)
    assert journal.all_trades(db)[0]["kind"] == "real"
