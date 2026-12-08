import datetime as dt
import json
from pathlib import Path

from nexusmarkets import names, scoring
from nexusmarkets.sources import congress, funds, insiders, market, t212, trump

F = Path(__file__).parent / "fixtures"


def load_names():
    names.index = names.NameIndex()
    names.index.load(json.loads((F / "company_tickers.json").read_text()))


def test_congress_row():
    row = {"member": "Nancy Pelosi", "member_slug": "nancy-pelosi", "chamber": "House", "state": "CA",
           "ticker": "nvda", "asset": "NVIDIA Corporation - Call Options", "type": "Purchase",
           "amount_range": "$1,000,001 - $5,000,000", "transaction_date": "2026-11-20",
           "disclosure_date": "2026-11-27", "filing_portal": "https://disclosures-clerk.house.gov/x"}
    e = congress.to_event(row)
    assert e.ticker == "NVDA" and e.side == "buy"
    assert (e.amount_low, e.amount_high) == (1_000_001, 5_000_000)
    assert e.detail["days_to_disclose"] == 7 and e.detail["is_option"]
    assert congress.to_event(row).id == e.id  # stable id = no duplicates
    assert congress.parse_amount("Over $50,000,000") == (50_000_000, None)
    assert congress.normalize_side("Sale (Partial)") == "sell"


def test_insider_feed_and_form4():
    filings = insiders.parse_feed((F / "feed.atom").read_text())
    assert len(filings) == 1  # duplicate entry and the 424B2 are dropped
    assert filings[0]["accession"] == "000001234526000077" and filings[0]["filed"] == "2026-12-05"
    form = insiders.parse_form4((F / "form4.xml").read_text())
    assert form["symbol"] == "ACME" and "Chief Executive Officer" in form["roles"]
    evs = insiders.summarize("acc", form, "u", "2026-12-05", min_value=100_000)
    assert len(evs) == 1
    e = evs[0]
    assert e.side == "buy" and e.amount_high == 20000 * 25.5 + 10000 * 26
    assert e.detail["stake_increase_pct"] == 60.0  # 30k bought on top of 50k
    assert insiders.summarize("acc", form, "u", None, min_value=10_000_000) == []
    assert insiders.parse_form4("<notit/>") is None


def test_13f_diff():
    load_names()
    cur = funds.parse_infotable((F / "info_cur.xml").read_text())
    prev = funds.parse_infotable((F / "info_prev.xml").read_text())
    evs = {e.ticker or e.asset: e for e in funds.diff("Berkshire", "1067983", cur, prev,
                                                       {"accession": "a", "filed": "2026-11-14", "period": "2026-09-30"}, "u")}
    assert evs["GOOGL"].side == "new"
    assert evs["CVX"].side == "exit"
    assert evs["AAPL"].side == "trim"
    assert "BAC" not in evs  # +2.6% shares: not a real change
    assert "TINY CO" not in evs  # crumb


def test_trump():
    load_names()
    docs = trump.trump_docs(json.loads((F / "oge.json").read_text()))
    assert len(docs) == 2
    assert docs[0]["url"].startswith("https://extapps2.oge.gov/201/Presiden.nsf/")
    rows = trump.parse_rows((F / "trump_ocr.txt").read_text())
    evs = {(e.ticker, e.side): e for e in trump.to_events(docs[0], rows)}
    assert ("NVDA", "buy") in evs and evs[("NVDA", "buy")].detail["trades"] == 2
    assert evs[("NVDA", "buy")].amount_low == 1_000_001 + 250_001
    assert ("AAPL", "sell") in evs and ("TSLA", "sell") in evs
    assert not any("GAS" in (e.asset or "") for e in evs.values())  # bond skipped


def test_names():
    load_names()
    assert names.index.match("APPLE INC") == "AAPL"
    assert names.index.match("Alphabet Inc. Class A") == "GOOGL"
    assert names.index.match("Something Unknown Ltd") is None


def test_chart_and_perf():
    payload = {"chart": {"result": [{"meta": {"regularMarketPrice": 110, "currency": "USD"},
                                     "timestamp": [1764547200, 1764633600, 1764720000],
                                     "indicators": {"quote": [{"close": [100, None, 105]}]}}]}}
    c = market.parse_chart(payload)
    assert c["price"] == 110 and len(c["series"]) == 2
    assert market.close_on(c["series"], "2025-12-02") == 105


def test_t212_rows():
    rows = t212.to_rows([{"ticker": "AAPL_US_EQ", "shortName": "AAPL", "type": "STOCK", "currencyCode": "USD"},
                         {"ticker": "EURUSD", "shortName": "EURUSD", "type": "FOREX"}])
    assert rows == [{"symbol": "AAPL", "ticker": "AAPL_US_EQ", "name": None, "isin": None, "currency": "USD", "type": "STOCK"}]


def test_scoring():
    today = dt.date.today().isoformat()
    e = {"source": "insider", "side": "buy", "ticker": "ACME", "amount_high": 1_500_000, "actor": "Jane Doe",
         "detail": {"role": "Chief Executive Officer, Director", "stake_increase_pct": 60}, "disclosed_on": today}
    s, why = scoring.score(e, {"ACME": {"insider", "congress"}}, {"ACME": {"n": 3, "execs": 1}})
    assert s == 100
    assert any("congress" in w for w in why) and any("3 different insiders" in w for w in why)
    assert all(w[0] in "+−" for w in why)  # every reason shows its points


def test_scoring_abtc_like():
    """Lone independent director, big buy, losing track record, sick company: should land well below 68."""
    today = dt.date.today().isoformat()
    e = {"source": "insider", "side": "buy", "ticker": "ABTC", "amount_high": 2_119_018, "actor": "Mateen Justin",
         "detail": {"role": "Director", "independent_director": True, "stake_increase_pct": 40,
                    "track_record": {"buys": 3, "avg_90d_pct": -25.0, "avg_excess_90d_pct": -30.0}},
         "disclosed_on": today}
    health = {"ABTC": {"net_income_ttm": -57e6, "from_peak_5y_pct": -95, "reverse_split_date": "2026-07-01", "price": 4.88}}
    s, why = scoring.score(e, {}, {"ABTC": {"n": 1, "execs": 0}}, health)
    assert s <= 20, (s, why)
    old_style, _ = scoring.score(dict(e, detail={"role": "Director", "independent_director": True, "stake_increase_pct": 40}), {}, {})
    assert old_style == 30 + 15 + 2 + 6


def test_stooq():
    today = dt.date.today()
    rows = "\n".join(f"{(today - dt.timedelta(days=d)).isoformat()},1,2,0.5,{100 + 10 - d},1000" for d in range(10, -1, -1))
    c = market.parse_stooq("Date,Open,High,Low,Close,Volume\n" + rows)
    assert c["price"] == 110 and c["prev_close"] == 109 and len(c["series"]) == 11
    assert market.parse_stooq("No data") is None


def test_13f_with_schema_attributes():
    xml = ('<?xml version="1.0"?>\n<informationTable xmlns="http://www.sec.gov/edgar/document/thirteenf/informationtable" '
           'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:schemaLocation="http://x y.xsd">\n'
           '<infoTable><nameOfIssuer>APPLE INC</nameOfIssuer><cusip>037833100</cusip><value>5</value>'
           '<shrsOrPrnAmt><sshPrnamt>2</sshPrnamt></shrsOrPrnAmt></infoTable></informationTable>')
    assert funds.parse_infotable(xml)["037833100"]["shares"] == 2


def test_chart_merges_history_and_live(monkeypatch, tmp_path):
    import asyncio
    from nexusmarkets.db import Db
    db = Db(str(tmp_path / "m.db"))
    today = dt.date.today()
    hist = {"series": [((today - dt.timedelta(days=2)).isoformat(), 10.0), ((today - dt.timedelta(days=1)).isoformat(), 11.0)],
            "price": 11.0, "currency": "USD", "name": "X"}

    async def h(db_, s):
        return hist

    async def live(db_, s):
        return {"price": 12.0, "prev_close": 11.0}

    async def none(db_, s):
        return None
    monkeypatch.setattr(market, "_history", h)
    monkeypatch.setattr(market, "_live", live)
    c = asyncio.run(market.chart(db, "x"))
    assert c["price"] == 12.0 and c["prev_close"] == 11.0 and c["series"][-1] == (today.isoformat(), 12.0) and not c["quote_only"]
    monkeypatch.setattr(market, "_history", none)
    c = asyncio.run(market.chart(db, "x"))
    assert c["quote_only"] and len(c["series"]) == 2
    monkeypatch.setattr(market, "_live", none)
    assert asyncio.run(market.chart(db, "x")) is None


def test_nasdaq_and_tiingo_parsers():
    n = market.parse_nasdaq({"data": {"tradesTable": {"rows": [
        {"date": "12/05/2026", "close": "$1,210.50"}, {"date": "12/04/2026", "close": "$1,200.00"}]}}})
    assert n["series"] == [("2026-12-04", 1200.0), ("2026-12-05", 1210.5)] and n["prev_close"] == 1200.0
    assert market.parse_nasdaq({"data": None}) is None
    t = market.parse_tiingo([{"date": "2026-12-04T00:00:00.000Z", "close": 10, "adjClose": 9.5}])
    assert t["series"] == [("2026-12-04", 9.5)]
