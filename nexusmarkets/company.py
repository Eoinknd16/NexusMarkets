"""Everything worth knowing about one company before a trade.

- Fundamentals from SEC XBRL filings (revenue, profit, EPS, cash, debt, shares) - free, official
- Recent material events from SEC 8-K filings (results, CEO changes, restatements...)
- Price statistics worked out from the daily chart (returns, 52-week range, volatility, beta)
- A short description from Wikipedia
- With a free FINNHUB_API_KEY: next earnings date, analyst ratings, logo, website, dividend yield
- "Things to know": plain facts that commonly matter for a trade, flagged by importance

None of this is a recommendation. It's the checklist a careful person would look at.
"""
from __future__ import annotations

import datetime as dt
import logging
import math
import re
import statistics
from urllib.parse import quote

from . import names, net
from .config import settings
from .sources import market, t212

log = logging.getLogger(__name__)

# What 8-K item numbers mean, and how much they usually matter (warn > watch > info).
ITEMS_8K = {
    "1.01": ("Signed a major agreement", "info"),
    "1.02": ("Ended a major agreement", "watch"),
    "1.03": ("Bankruptcy or receivership", "warn"),
    "1.05": ("Cybersecurity incident", "warn"),
    "2.01": ("Completed an acquisition or sale of assets", "info"),
    "2.02": ("Released quarterly/annual results", "info"),
    "2.03": ("Took on significant new debt", "watch"),
    "2.04": ("Debt default or acceleration triggered", "warn"),
    "2.05": ("Restructuring / layoffs", "watch"),
    "2.06": ("Material write-down (impairment)", "watch"),
    "3.01": ("Delisting notice or failing listing rules", "warn"),
    "3.02": ("Sold unregistered shares (dilution)", "watch"),
    "3.03": ("Changed shareholder rights", "watch"),
    "4.01": ("Changed auditor", "watch"),
    "4.02": ("Past financial statements can't be relied on (restatement)", "warn"),
    "5.01": ("Change in control of the company", "warn"),
    "5.02": ("Director or executive joined/left", "watch"),
    "5.03": ("Changed bylaws or fiscal year", "info"),
    "5.07": ("Shareholder vote results", "info"),
    "7.01": ("Shared information with investors (Reg FD)", "info"),
    "8.01": ("Other notable event", "info"),
}

REVENUE = ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet",
           "RevenueFromContractWithCustomerIncludingAssessedTax", "TotalRevenuesAndOtherIncome"]
NET_INCOME = ["NetIncomeLoss", "ProfitLoss", "NetIncomeLossAvailableToCommonStockholdersBasic"]
EPS = ["EarningsPerShareDiluted", "EarningsPerShareBasicAndDiluted", "EarningsPerShareBasic"]
CASH = ["CashAndCashEquivalentsAtCarryingValue", "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"]
DEBT = ["LongTermDebtNoncurrent", "LongTermDebt", "LongTermDebtAndCapitalLeaseObligations"]


# ---- SEC fundamentals ---------------------------------------------------------------------

def _facts(cf: dict, concepts: list[str], unit: str) -> list[dict]:
    """First concept that has data in the given unit."""
    gaap = cf.get("facts", {}).get("us-gaap", {})
    best: list[dict] = []
    for c in concepts:
        rows = gaap.get(c, {}).get("units", {}).get(unit, [])
        # Pick the concept with the most recent data (companies switch concepts over the years).
        if rows and (not best or max(r.get("end", "") for r in rows) > max(r.get("end", "") for r in best)):
            best = rows
    return best


def quarterly(rows: list[dict]) -> list[tuple[str, float]]:
    """[(quarter label 'CY2025Q3', value)], oldest first. Missing Q4s are derived as year minus Q1-Q3."""
    q = {r["frame"]: r["val"] for r in rows if re.fullmatch(r"CY\d{4}Q[1-4]", r.get("frame", ""))}
    years = {r["frame"]: r["val"] for r in rows if re.fullmatch(r"CY\d{4}", r.get("frame", ""))}
    for y, total in years.items():
        parts = [q.get(f"{y}Q{i}") for i in (1, 2, 3)]
        if f"{y}Q4" not in q and all(p is not None for p in parts):
            q[f"{y}Q4"] = total - sum(parts)
    return sorted(q.items())


def latest_instant(rows: list[dict]) -> tuple[str, float] | None:
    if not rows:
        return None
    r = max(rows, key=lambda r: (r.get("end", ""), r.get("filed", "")))
    return r.get("end"), r["val"]


def fundamentals(cf: dict) -> dict:
    out: dict = {}
    rev = quarterly(_facts(cf, REVENUE, "USD"))
    ni = quarterly(_facts(cf, NET_INCOME, "USD"))
    eps = quarterly(_facts(cf, EPS, "USD/shares"))

    def ttm(series):
        return sum(v for _, v in series[-4:]) if len(series) >= 4 else None

    def yoy(series):
        if len(series) >= 5 and series[-5][1]:
            return (series[-1][1] / series[-5][1] - 1) * 100
        return None

    out["revenue_ttm"] = ttm(rev)
    out["revenue_growth_yoy_pct"] = _r(yoy(rev))
    out["net_income_ttm"] = ttm(ni)
    out["eps_ttm"] = _r(ttm(eps), 2)
    out["profit_margin_pct"] = _r(out["net_income_ttm"] / out["revenue_ttm"] * 100) if out["revenue_ttm"] and out["net_income_ttm"] is not None else None
    out["quarters"] = [{"q": k, "revenue": dict(rev).get(k), "net_income": dict(ni).get(k)} for k, _ in rev[-8:]]
    out["latest_quarter"] = rev[-1][0] if rev else None
    cash = latest_instant(_facts(cf, CASH, "USD"))
    debt = latest_instant(_facts(cf, DEBT, "USD"))
    out["cash"] = cash[1] if cash else None
    out["long_term_debt"] = debt[1] if debt else None
    share_rows = cf.get("facts", {}).get("dei", {}).get("EntityCommonStockSharesOutstanding", {}).get("units", {}).get("shares", [])
    shares = latest_instant(share_rows)
    out["shares_outstanding"] = shares[1] if shares else None
    out["reverse_split_date"] = reverse_split(share_rows)
    return out


def reverse_split(rows: list[dict], within_days: int = 400) -> str | None:
    """Share count falling by half or more between reports = a reverse split (companies rarely buy back half)."""
    pts = sorted({r["end"]: r["val"] for r in rows if r.get("end") and r.get("val")}.items())
    cutoff = (dt.date.today() - dt.timedelta(days=within_days)).isoformat()
    for (d0, v0), (d1, v1) in zip(pts, pts[1:]):
        if d1 >= cutoff and v1 <= v0 * 0.5:
            return d1
    return None


async def health(db, sym: str) -> dict:
    """Light company-health check used by the score (cached a day): losses, collapse from peak, reverse split, price."""
    sym = sym.upper()
    hit = db.cache_get(f"health:{sym}", 86400)
    if hit is not None:
        return hit
    out: dict = {}
    await _safe(names.ensure_loaded(db))
    cik = names.index.cik.get(sym)
    if cik and settings.sec_ready:
        cf = await _safe(_sec_json(db, f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json", f"facts:{cik}", 24 * 3600))
        if cf:
            f = fundamentals(cf)
            out["net_income_ttm"] = f.get("net_income_ttm")
            out["revenue_growth_yoy_pct"] = f.get("revenue_growth_yoy_pct")
            out["reverse_split_date"] = f.get("reverse_split_date")
    c = await market.chart(db, sym, "5y", live=False)
    if c and len(c["series"]) >= 30:
        closes = [v for _, v in c["series"]]
        out["price"] = closes[-1]
        out["from_peak_5y_pct"] = _r((closes[-1] / max(closes) - 1) * 100)
        yr = closes[-252:]
        out["from_high_1y_pct"] = _r((closes[-1] / max(yr) - 1) * 100)
        out["change_3m_pct"] = _r((closes[-1] / closes[-63] - 1) * 100) if len(closes) > 63 else None
    db.cache_put(f"health:{sym}", out)
    return out


def recent_filings(subs: dict, days: int = 120) -> list[dict]:
    r = subs.get("filings", {}).get("recent", {})
    cutoff = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    cik = str(int(subs.get("cik", 0) or 0))
    out = []
    for i, form in enumerate(r.get("form", [])):
        filed = r["filingDate"][i]
        if filed < cutoff:
            break
        if form not in ("8-K", "8-K/A", "10-Q", "10-K", "S-1", "S-3", "424B5", "SC 13D", "SC 13G", "DEF 14A"):
            continue
        acc = r["accessionNumber"][i]
        url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/{r['primaryDocument'][i]}"
        items = [x.strip() for x in (r.get("items", [""] * (i + 1))[i] or "").split(",") if x.strip()]
        meaning = [ITEMS_8K[x] for x in items if x in ITEMS_8K and x != "9.01"]
        level = "info"
        for _, lv in meaning:
            if lv == "warn" or (lv == "watch" and level == "info"):
                level = lv
        what = {"10-Q": "Quarterly report", "10-K": "Annual report", "S-1": "Registering new shares",
                "S-3": "Registering shares to sell (possible dilution)", "424B5": "Selling new shares (dilution)",
                "SC 13D": "An investor now owns 5%+ and may push for change", "SC 13G": "A large passive holder crossed 5%",
                "DEF 14A": "Shareholder meeting / proxy"}.get(form)
        if form in ("424B5", "S-3"):
            level = "watch"
        out.append({"form": form, "filed": filed, "url": url, "level": level,
                    "what": "; ".join(m for m, _ in meaning) if meaning else (what or form)})
    return out[:15]


def estimate_next_earnings(subs: dict) -> str | None:
    """No earnings calendar without Finnhub: last 10-Q/10-K date + ~91 days."""
    r = subs.get("filings", {}).get("recent", {})
    for i, form in enumerate(r.get("form", [])):
        if form in ("10-Q", "10-K"):
            d = dt.date.fromisoformat(r["filingDate"][i]) + dt.timedelta(days=91)
            while d < dt.date.today():
                d += dt.timedelta(days=91)
            return d.isoformat()
    return None


# ---- price statistics -----------------------------------------------------------------------

def price_stats(series: list, bench: list | None) -> dict:
    if len(series) < 30:
        return {}
    closes = [c for _, c in series]
    dates = [d for d, _ in series]
    last = closes[-1]

    def ret(days):
        target = (dt.date.fromisoformat(dates[-1]) - dt.timedelta(days=days)).isoformat()
        start = market.close_on(series, target)
        return _r((last / start - 1) * 100) if start else None

    year_ago = (dt.date.fromisoformat(dates[-1]) - dt.timedelta(days=365)).isoformat()
    yr = [c for d, c in series if d >= year_ago]
    ytd_start = market.close_on(series, dates[-1][:4] + "-01-01")
    daily = [closes[i] / closes[i - 1] - 1 for i in range(max(1, len(closes) - 252), len(closes))]
    vol = statistics.pstdev(daily) * math.sqrt(252) * 100 if len(daily) > 20 else None
    peak, dd = yr[0], 0.0
    for c in yr:
        peak = max(peak, c)
        dd = min(dd, c / peak - 1)
    out = {
        "change_1w_pct": ret(7), "change_1m_pct": ret(30), "change_3m_pct": ret(91), "change_6m_pct": ret(182),
        "change_1y_pct": ret(365), "change_5y_pct": ret(5 * 365),
        "change_ytd_pct": _r((last / ytd_start - 1) * 100) if ytd_start else None,
        "high_52w": max(yr), "low_52w": min(yr),
        "from_high_pct": _r((last / max(yr) - 1) * 100), "from_low_pct": _r((last / min(yr) - 1) * 100),
        "volatility_pct": _r(vol), "max_drawdown_1y_pct": _r(dd * 100),
    }
    if bench:
        b = dict(bench)
        pairs = [(c, b.get(d)) for d, c in series[-253:]]
        pairs = [(c, x) for c, x in pairs if x]
        if len(pairs) > 60:
            rs = [pairs[i][0] / pairs[i - 1][0] - 1 for i in range(1, len(pairs))]
            rb = [pairs[i][1] / pairs[i - 1][1] - 1 for i in range(1, len(pairs))]
            mb = statistics.mean(rb)
            var = sum((x - mb) ** 2 for x in rb)
            if var:
                ms = statistics.mean(rs)
                out["beta"] = _r(sum((rs[i] - ms) * (rb[i] - mb) for i in range(len(rs))) / var, 2)
        spy_1y = market.close_on(bench, year_ago)
        if spy_1y and out["change_1y_pct"] is not None:
            out["vs_spy_1y_pct"] = _r(out["change_1y_pct"] - (bench[-1][1] / spy_1y - 1) * 100)
    return out


# ---- flags ---------------------------------------------------------------------------------------

def things_to_know(c: dict) -> list[dict]:
    """Plain facts that often matter for a trade. level: warn | watch | info | good."""
    out: list[dict] = []

    def add(level, text):
        out.append({"level": level, "text": text})

    today = dt.date.today()
    e = c.get("earnings") or {}
    if e.get("date"):
        days = (dt.date.fromisoformat(e["date"]) - today).days
        est = "" if e.get("confirmed") else " (estimated from past filings)"
        if 0 <= days <= 7:
            add("warn", f"Results due in {days} day{'s' if days != 1 else ''}{est}. Prices often jump 5-15% either way on results day.")
        elif 0 <= days <= 21:
            add("watch", f"Results due in {days} days ({e['date']}){est}.")
    for f in c.get("filings", []):
        if f["level"] in ("warn", "watch") and (today - dt.date.fromisoformat(f["filed"])).days <= 45:
            add(f["level"], f"{f['filed']}: {f['what']} ({f['form']})")
    p = c.get("price_stats") or {}
    q = c.get("quote") or {}
    price = q.get("price")
    if p.get("from_high_pct") is not None and p["from_high_pct"] >= -3:
        add("info", "Trading near its 52-week high.")
    if p.get("from_low_pct") is not None and p["from_low_pct"] <= 5:
        add("watch", "Trading near its 52-week low.")
    if p.get("change_1w_pct") is not None and abs(p["change_1w_pct"]) >= 10:
        add("watch", f"Moved {p['change_1w_pct']:+.0f}% in the last week. Check the news for why.")
    if p.get("volatility_pct") and p["volatility_pct"] >= 60:
        add("watch", f"Very volatile: swings about {p['volatility_pct']:.0f}% a year (the S&P 500 is around 15-20%).")
    if p.get("max_drawdown_1y_pct") is not None and p["max_drawdown_1y_pct"] <= -40:
        add("watch", f"Fell {abs(p['max_drawdown_1y_pct']):.0f}% from its peak at some point this year.")
    fdm = c.get("fundamentals") or {}
    if fdm.get("net_income_ttm") is not None and fdm["net_income_ttm"] < 0:
        add("watch", "Losing money over the last 12 months.")
    g = fdm.get("revenue_growth_yoy_pct")
    if g is not None and g <= -10:
        add("watch", f"Revenue down {abs(g):.0f}% on a year ago.")
    elif g is not None and g >= 25:
        add("good", f"Revenue up {g:.0f}% on a year ago.")
    cap = c.get("market_cap")
    if price is not None and price < 5:
        add("warn", "Penny stock (under $5): big swings, wide spreads, easy to manipulate.")
    if cap is not None and cap < 300e6:
        add("watch", "Small company (under $300M): moves fast and can be hard to sell.")
    if fdm.get("cash") and fdm.get("long_term_debt") and fdm["long_term_debt"] > 3 * fdm["cash"]:
        add("watch", "Long-term debt is more than three times its cash.")
    s = c.get("signals") or {}
    if s.get("insider_buys", 0) >= 2:
        add("good", f"{s['insider_buys']} insider purchases in the last 90 days.")
    if s.get("congress_buys", 0) >= 2:
        add("info", f"{s['congress_buys']} Congress purchases disclosed in the last 90 days.")
    if s.get("congress_sells", 0) >= 3:
        add("info", f"{s['congress_sells']} Congress sales disclosed in the last 90 days.")
    a = c.get("analysts") or {}
    if a.get("total"):
        add("info", f"Analysts: {a['buy']} buy · {a['hold']} hold · {a['sell']} sell ({a['period']}).")
    t = c.get("t212")
    if t is not None and not t.get("available"):
        add("watch", "Not found on Trading 212.")
    order = {"warn": 0, "watch": 1, "good": 2, "info": 3}
    return sorted(out, key=lambda x: order[x["level"]])


# ---- assembly -----------------------------------------------------------------------------------

def _r(v, n: int = 1):
    return round(v, n) if isinstance(v, (int, float)) and not math.isnan(v) else None


async def _wiki(name: str) -> dict | None:
    q = re.sub(r"\b(inc|corp|corporation|co|ltd|plc|holdings|group|class [a-c]|/[a-z]+/)\b\.?", "", name, flags=re.I).strip(" ,.")
    r = await net.get("https://en.wikipedia.org/w/api.php", params={
        "action": "query", "list": "search", "srsearch": f"{q} company", "srlimit": 1, "format": "json"})
    hits = r.json().get("query", {}).get("search", [])
    if not hits:
        return None
    title = hits[0]["title"]
    s = (await net.get("https://en.wikipedia.org/api/rest_v1/page/summary/" + quote(title.replace(" ", "_")))).json()
    if s.get("type") == "disambiguation":
        return None
    return {"title": s.get("title"), "text": s.get("extract"), "url": s.get("content_urls", {}).get("desktop", {}).get("page")}


async def _finnhub(path: str, **params) -> dict | list | None:
    if not settings.finnhub_key:
        return None
    try:
        return (await net.get(f"https://finnhub.io/api/v1{path}", params={**params, "token": settings.finnhub_key})).json()
    except Exception as e:
        log.info("finnhub %s: %s", path, e)
        return None


async def _safe(coro, default=None):
    try:
        return await coro
    except Exception as e:
        log.info("company part failed: %s", e)
        return default


async def company(db, sym: str) -> dict:
    sym = sym.upper()
    hit = db.cache_get(f"company:{sym}", 15 * 60)
    if hit:
        return hit
    # Company details barely change in a day: reuse them (from the nightly picks run, say) and only refresh the price.
    old = db.cache_get(f"company:{sym}", 12 * 3600)
    if old:
        chart = await _safe(market.chart(db, sym, "2y", max_age=600))
        if chart:
            old["quote"] = {k: chart.get(k) for k in ("price", "prev_close", "currency")}
        return old
    await _safe(names.ensure_loaded(db))
    cik = names.index.cik.get(sym) or names.index.cik.get(sym.replace(".", "-"))
    out: dict = {"symbol": sym, "name": names.index.title.get(sym)}

    chart = await market.chart(db, sym, "5y")
    bench = await market.chart(db, "SPY", "5y", max_age=6 * 3600)
    if chart:
        out["quote"] = {k: chart.get(k) for k in ("price", "prev_close", "currency")}
        out["name"] = chart.get("name") or out["name"]
        out["price_stats"] = price_stats(chart["series"], bench["series"] if bench else None)

    subs = None
    if cik and settings.sec_ready:
        subs = await _safe(_sec_json(db, f"https://data.sec.gov/submissions/CIK{cik}.json", f"subs:{cik}", 6 * 3600))
        cf = await _safe(_sec_json(db, f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json", f"facts:{cik}", 24 * 3600))
        if cf:
            out["fundamentals"] = fundamentals(cf)
        if subs:
            out["name"] = out.get("name") or subs.get("name")
            out["industry"] = subs.get("sicDescription")
            out["exchange"] = ", ".join(subs.get("exchanges") or []) or None
            out["website"] = subs.get("website") or None
            out["filings"] = recent_filings(subs)
    shares = (out.get("fundamentals") or {}).get("shares_outstanding")
    price = (out.get("quote") or {}).get("price")
    if shares and price:
        out["market_cap"] = shares * price
    eps = (out.get("fundamentals") or {}).get("eps_ttm")
    if eps and price and eps > 0:
        out["pe_ratio"] = _r(price / eps)

    # Optional Finnhub extras.
    prof = await _finnhub("/stock/profile2", symbol=sym)
    if isinstance(prof, dict) and prof:
        out["logo"] = prof.get("logo") or None
        out["website"] = prof.get("weburl") or out.get("website")
        out["industry"] = prof.get("finnhubIndustry") or out.get("industry")
        out["country"] = prof.get("country")
        if prof.get("marketCapitalization"):
            out["market_cap"] = prof["marketCapitalization"] * 1e6
    met = await _finnhub("/stock/metric", symbol=sym, metric="all")
    if isinstance(met, dict):
        m = met.get("metric", {})
        out["dividend_yield_pct"] = _r(m.get("dividendYieldIndicatedAnnual") or m.get("currentDividendYieldTTM"), 2)
        out["pe_ratio"] = _r(m.get("peTTM")) or out.get("pe_ratio")
        out.setdefault("price_stats", {})["beta"] = _r(m.get("beta"), 2) or (out.get("price_stats") or {}).get("beta")
    today = dt.date.today()
    cal = await _finnhub("/calendar/earnings", symbol=sym, **{"from": today.isoformat(), "to": (today + dt.timedelta(days=120)).isoformat()})
    nxt = sorted((cal or {}).get("earningsCalendar", []) if isinstance(cal, dict) else [], key=lambda x: x.get("date", ""))
    if nxt:
        n = nxt[0]
        out["earnings"] = {"date": n.get("date"), "confirmed": True, "eps_estimate": n.get("epsEstimate"),
                           "revenue_estimate": n.get("revenueEstimate"), "time": n.get("hour")}
    elif subs:
        d = estimate_next_earnings(subs)
        if d:
            out["earnings"] = {"date": d, "confirmed": False}
    rec = await _finnhub("/stock/recommendation", symbol=sym)
    if isinstance(rec, list) and rec:
        r0 = rec[0]
        buy, hold, sell = r0.get("strongBuy", 0) + r0.get("buy", 0), r0.get("hold", 0), r0.get("sell", 0) + r0.get("strongSell", 0)
        out["analysts"] = {"buy": buy, "hold": hold, "sell": sell, "total": buy + hold + sell, "period": r0.get("period")}

    if out.get("name"):
        out["about"] = await _safe(_cached_wiki(db, out["name"]))

    since = (today - dt.timedelta(days=90)).isoformat()
    rows = db.query("SELECT source, side, COUNT(*) AS n FROM events WHERE ticker=? AND COALESCE(disclosed_on, traded_on, '') >= ? GROUP BY source, side", (sym, since))
    sig = {}
    for r in rows:
        if r["side"] in ("buy", "sell"):
            sig[f"{r['source']}_{r['side']}s"] = r["n"]
    out["signals"] = sig
    out["t212"] = t212.availability(db, sym)
    out["things_to_know"] = things_to_know(out)
    out["finnhub"] = bool(settings.finnhub_key)
    db.cache_put(f"company:{sym}", out)
    return out


async def _sec_json(db, url: str, key: str, max_age: float):
    hit = db.cache_get(key, max_age)
    if hit is not None:
        return hit
    data = (await net.get(url)).json()
    if key.startswith("facts:"):
        # Keep only what's used; the full file can be tens of MB.
        keep = set(REVENUE + NET_INCOME + EPS + CASH + DEBT)
        data = {"facts": {"us-gaap": {k: v for k, v in data.get("facts", {}).get("us-gaap", {}).items() if k in keep},
                          "dei": {k: v for k, v in data.get("facts", {}).get("dei", {}).items() if k == "EntityCommonStockSharesOutstanding"}}}
    db.cache_put(key, data)
    return data


async def _cached_wiki(db, name: str):
    key = f"wiki:{name}"
    hit = db.cache_get(key, 30 * 86400)
    if hit is not None:
        return hit or None
    w = await _wiki(name)
    db.cache_put(key, w or {})
    return w


async def quotes(db, symbols: list[str]) -> list[dict]:
    out = []
    for s in symbols[:25]:
        c = await market.chart(db, s, "5y")
        if not c:
            out.append({"symbol": s})
            continue
        price, prev = c.get("price"), c.get("prev_close")
        # Yahoo's chartPreviousClose is the close before the range starts; use the series instead.
        if len(c["series"]) >= 2:
            prev = c["series"][-2][1] if c["series"][-1][1] == price else c["series"][-1][1]
        out.append({"symbol": s, "price": price, "prev_close": prev, "currency": c.get("currency"),
                    "change_pct": _r((price / prev - 1) * 100, 2) if price and prev else None,
                    "spark": [round(v, 4) for _, v in c["series"][-30:]]})
    return out
