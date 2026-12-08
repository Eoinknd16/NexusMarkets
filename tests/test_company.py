import asyncio
import datetime as dt

from nexusmarkets import company, names
from nexusmarkets.config import settings
from nexusmarkets.db import Db
from nexusmarkets.sources import market

TODAY = dt.date.today()


def facts():
    def q(concept_vals, unit="USD"):
        return {"units": {unit: concept_vals}}
    rev = [{"frame": f"CY2025Q{i}", "val": 100 + 10 * i, "end": f"2025-0{3 * i}-28"} for i in (1, 2, 3)]
    rev += [{"frame": "CY2025", "val": 110 + 120 + 130 + 140, "end": "2025-12-31"}]  # Q4 = 500 - 360 = 140
    rev += [{"frame": "CY2026Q1", "val": 150, "end": "2026-03-31"}]
    rev += [{"frame": "CY2024Q4", "val": 90, "end": "2024-12-31"}]
    ni = [{"frame": r["frame"], "val": -5, "end": r["end"]} for r in rev if "Q" in r["frame"]]
    eps = [{"frame": r["frame"], "val": 0.5, "end": r["end"]} for r in rev if "Q" in r["frame"]]
    return {"facts": {
        "us-gaap": {"Revenues": q(rev), "NetIncomeLoss": q(ni), "EarningsPerShareDiluted": q(eps, "USD/shares"),
                    "CashAndCashEquivalentsAtCarryingValue": q([{"val": 10, "end": "2026-03-31", "filed": "x"}]),
                    "LongTermDebt": q([{"val": 100, "end": "2026-03-31", "filed": "x"}])},
        "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": [{"val": 1000, "end": "2026-04-20", "filed": "x"}]}}},
    }}


def subs():
    d = lambda n: (TODAY - dt.timedelta(days=n)).isoformat()  # noqa: E731
    return {"cik": "12345", "name": "ACME WIDGETS INC", "sicDescription": "Widgets", "exchanges": ["Nasdaq"],
            "filings": {"recent": {
                "form": ["8-K", "4", "10-Q", "8-K"], "filingDate": [d(3), d(5), d(40), d(200)],
                "accessionNumber": ["0001-26-1", "0001-26-2", "0001-26-3", "0001-25-9"],
                "primaryDocument": ["a.htm", "b.xml", "c.htm", "d.htm"], "items": ["5.02,9.01", "", "", "2.02"]}}}


def test_fundamentals():
    f = company.fundamentals(facts())
    q = dict(company.quarterly(company._facts(facts(), company.REVENUE, "USD")))
    assert q["CY2025Q4"] == 140
    assert f["revenue_ttm"] == 120 + 130 + 140 + 150
    assert f["revenue_growth_yoy_pct"] == round((150 / 110 - 1) * 100, 1)
    assert f["net_income_ttm"] == -20 and f["eps_ttm"] == 2.0
    assert f["shares_outstanding"] == 1000 and f["long_term_debt"] == 100


def test_filings_and_earnings_estimate():
    fl = company.recent_filings(subs())
    assert [x["form"] for x in fl] == ["8-K", "10-Q"]  # Form 4 skipped, 200-day-old 8-K too old
    assert fl[0]["level"] == "watch" and "executive" in fl[0]["what"]
    est = company.estimate_next_earnings(subs())
    assert est >= TODAY.isoformat()


def series(n, start=100.0, step=0.1):
    d0 = TODAY - dt.timedelta(days=n)
    return [((d0 + dt.timedelta(days=i)).isoformat(), start + step * i + (3 if i % 2 else 0)) for i in range(n + 1)]


def test_price_stats_and_flags():
    s = series(800)
    p = company.price_stats(s, series(800, 400, 0.05))
    assert p["high_52w"] >= p["low_52w"] and p["change_1y_pct"] > 0 and "beta" in p
    c = {"price_stats": p, "quote": {"price": 3.0}, "fundamentals": company.fundamentals(facts()),
         "filings": company.recent_filings(subs()), "earnings": {"date": (TODAY + dt.timedelta(days=4)).isoformat(), "confirmed": False},
         "market_cap": 3000, "signals": {"insider_buys": 2}, "t212": {"available": False}}
    flags = company.things_to_know(c)
    texts = " | ".join(f["text"] for f in flags)
    assert flags[0]["level"] == "warn"
    for needle in ("Results due in 4 days", "Penny stock", "Losing money", "insider purchases", "Not found on Trading 212", "executive"):
        assert needle in texts, needle


def test_company_endpoint_offline(tmp_path, monkeypatch):
    db = Db(str(tmp_path / "c.db"))

    async def fake_chart(db_, sym, rng="2y", max_age=0, live=True):
        return {"price": 180.0, "prev_close": 1.0, "currency": "USD", "name": "Acme Widgets", "series": series(800)}

    async def fake_sec(db_, url, key, max_age):
        return facts() if key.startswith("facts") else subs()

    async def no_wiki(db_, name):
        return {"title": "Acme", "text": "Makes widgets.", "url": "u"}

    monkeypatch.setattr(market, "chart", fake_chart)
    monkeypatch.setattr(company, "_sec_json", fake_sec)
    monkeypatch.setattr(company, "_cached_wiki", no_wiki)
    monkeypatch.setattr(settings, "sec_user_agent", "Test t@example.com")
    monkeypatch.setattr(names, "index", names.NameIndex())
    names.index.load({"0": {"cik_str": 12345, "ticker": "ACME", "title": "ACME WIDGETS INC"}})
    out = asyncio.run(company.company(db, "acme"))
    assert out["market_cap"] == 180_000 and out["industry"] == "Widgets"
    assert out["about"]["text"] == "Makes widgets." and out["earnings"]["confirmed"] is False
    assert out["things_to_know"]
    q = asyncio.run(company.quotes(db, ["ACME"]))[0]
    assert q["price"] == 180.0 and len(q["spark"]) == 30 and q["change_pct"] is not None
