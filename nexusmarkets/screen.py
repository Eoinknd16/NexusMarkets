"""Market-wide screen, so picks aren't limited to stocks someone has just disclosed trading.

Universe: S&P 500 + your watchlist, journal and any stock with a recent signal.
Each stock gets a quick score from Finnhub's free per-company metrics (one call each, cached a day),
built on the two factors with the longest research record (momentum and quality) plus sanity checks
on valuation and debt. The best ones go on to the full Nexus review in picks.py.

Needs FINNHUB_API_KEY. Finnhub's free plan allows 60 calls a minute, so a full pass takes ~10 minutes.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import logging

from . import journal, net
from .config import settings
from .scoring import Score

log = logging.getLogger(__name__)
SP500_CSV = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"
FALLBACK = ("AAPL MSFT NVDA AMZN GOOGL META AVGO TSLA BRK.B JPM LLY V UNH XOM MA COST HD PG JNJ WMT NFLX ABBV BAC CRM "
            "ORCL CVX KO AMD MRK PEP ADBE TMO LIN ACN MCD CSCO ABT WFC DHR INTU QCOM TXN IBM GE CAT AMGN NOW ISRG PM SPGI").split()


async def universe(db) -> list[dict]:
    hit = db.cache_get("sp500", 7 * 86400)
    if hit:
        return hit
    rows = []
    try:
        text = (await net.get(SP500_CSV)).text
        for r in csv.DictReader(io.StringIO(text)):
            if r.get("Symbol"):
                rows.append({"symbol": r["Symbol"].strip().upper(), "name": r.get("Security"), "sector": r.get("GICS Sector")})
    except Exception as e:
        log.warning("S&P 500 list: %s (using a short built-in list)", e)
    if len(rows) < 100:
        rows = [{"symbol": s, "name": None, "sector": None} for s in FALLBACK]
    db.cache_put("sp500", rows)
    return rows


async def metrics(db, sym: str) -> dict | None:
    key = f"metric:{sym}"
    hit = db.cache_get(key, 86400)
    if hit is not None:
        return hit or None
    m = None
    try:
        r = (await net.get("https://finnhub.io/api/v1/stock/metric", params={"symbol": sym, "metric": "all", "token": settings.finnhub_key})).json()
        m = r.get("metric") or None
    except Exception as e:
        log.info("metric %s: %s", sym, e)
    db.cache_put(key, m or {})
    return m


def quality_points(s: Score, m: dict) -> None:
    """Momentum + quality + sanity. Shared by the screen and the Nexus review."""
    r26 = m.get("26WeekPriceReturnDaily")
    r52 = m.get("52WeekPriceReturnDaily")
    if r26 is not None and r26 >= 20:
        s.add(7, f"Strong 6-month momentum ({r26:+.0f}%)")
    elif r26 is not None and r26 <= -25:
        s.add(-7, f"Falling: {r26:+.0f}% over 6 months")
    if r52 is not None and r52 >= 30:
        s.add(4, f"Up {r52:.0f}% over the year")
    g = m.get("revenueGrowthTTMYoy")
    if g is not None and g >= 15:
        s.add(6, f"Revenue growing {g:.0f}% a year")
    elif g is not None and g <= -10:
        s.add(-5, f"Revenue shrinking {g:.0f}% a year")
    eg = m.get("epsGrowthTTMYoy")
    if eg is not None and eg >= 20:
        s.add(4, f"Earnings per share growing {eg:.0f}% a year")
    margin = m.get("netProfitMarginTTM")
    if margin is not None and margin >= 15:
        s.add(5, f"Highly profitable ({margin:.0f}% net margin)")
    elif margin is not None and margin < 0:
        s.add(-8, "Losing money")
    roe = m.get("roeTTM")
    if roe is not None and roe >= 15:
        s.add(3, f"High return on equity ({roe:.0f}%)")
    pe = m.get("peTTM") or m.get("peBasicExclExtraTTM")
    if pe is not None and 0 < pe < 20:
        s.add(3, f"Reasonably priced (P/E {pe:.0f})")
    elif pe is not None and pe > 80:
        s.add(-4, f"Expensive (P/E {pe:.0f})")
    de = m.get("totalDebt/totalEquityQuarterly") or m.get("totalDebt/totalEquityAnnual")
    if de is not None and de > 2.5:
        s.add(-4, f"Heavy debt ({de:.1f}x equity)")


def screen_score(m: dict) -> tuple[int, list[str]]:
    s = Score()
    s.add(40, "Starting point (neutral)")
    quality_points(s, m)
    return max(0, min(100, s.total)), s.why


async def run(db, force: bool = False) -> list:
    """Daily, from 10:30 UTC so it's done before picks are built at 12:00. Resumes from cache if interrupted."""
    if not settings.finnhub_key:
        return []
    now = dt.datetime.now(dt.timezone.utc)
    last = json.loads(db.get_kv("screen_json") or "{}")
    if not force and (last.get("day") == now.date().isoformat() or (now.hour, now.minute) < (10, 30)):
        return []
    syms = {u["symbol"]: u for u in await universe(db)}
    extra = [r["ticker"] for r in db.query("SELECT DISTINCT ticker FROM events WHERE ticker IS NOT NULL AND COALESCE(disclosed_on, traded_on, '') >= ?",
                                         ((now.date() - dt.timedelta(days=30)).isoformat(),))]
    extra += [t["ticker"] for t in journal.all_trades(db)]
    extra += [s.strip().upper() for s in (db.get_kv("watchlist") or "").split(",") if s.strip()]
    for t in extra:
        syms.setdefault(t, {"symbol": t, "name": None, "sector": None})
    results = []
    for sym, u in syms.items():
        m = await metrics(db, sym)
        if not m:
            continue
        mc = m.get("marketCapitalization")
        if mc is not None and mc < 300:  # Finnhub reports $ millions: skip under $300M
            continue
        sc, why = screen_score(m)
        results.append({"ticker": sym, "name": u.get("name"), "sector": u.get("sector"), "score": sc, "reasons": why[1:]})
    results.sort(key=lambda r: -r["score"])
    db.set_kv("screen_json", json.dumps({"day": now.date().isoformat(), "count": len(results), "top": results[:100]}))
    log.info("screen: %d stocks scored", len(results))
    # If today's picks were built before this screen finished, rebuild them so they include it.
    from . import picks
    today = json.loads(db.get_kv("picks_today") or "{}")
    if today.get("day") == now.date().isoformat() and not today.get("used_screen"):
        await picks.build(db, today["day"])
    return []


def top(db, n: int = 25) -> list[dict]:
    return (json.loads(db.get_kv("screen_json") or "{}").get("top") or [])[:n]
