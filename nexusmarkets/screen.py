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


NASDAQ_SCREENER = "https://api.nasdaq.com/api/screener/stocks"
STYLES = ("spec", "swing", "growth", "quality")
STYLE_LABELS = {"spec": "High-risk bets (days to weeks)", "swing": "Swing trades (weeks)", "growth": "Growth (months)",
                "quality": "Long-term holds (years)"}
SCREEN_VERSION = 2  # 2: adds the small/cheap pool for high-risk bets

STYLE_HINTS = {
    "spec": "Cheap and small stocks (including under $5) with a sudden burst of buying and a fresh move up. Big upside in days to weeks, and big, fast losses are common: small stakes only.",
    "swing": "Stocks already moving up with room to run. Hold a few weeks with a stop-loss.",
    "growth": "Fast-growing companies with momentum. Hold for months.",
    "quality": "Strong, steady businesses to hold for years and check every quarter.",
}


def _num(v) -> float | None:
    try:
        return float(str(v).replace("$", "").replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return None


def parse_screener(payload: dict, min_cap: float = 3e8, min_price: float = 3, min_volume: float = 300_000) -> list[dict]:
    rows = ((payload or {}).get("data") or {}).get("rows") or []
    out = []
    for r in rows:
        sym = (r.get("symbol") or "").strip().upper()
        if not sym or any(ch in sym for ch in "^/ ") or len(sym) > 5:
            continue  # preferred shares, warrants, units
        price, cap, vol = _num(r.get("lastsale")), _num(r.get("marketCap")), _num(r.get("volume"))
        if not price or not cap or not vol or cap < min_cap or price < min_price or vol < min_volume:
            continue
        out.append({"symbol": sym, "name": r.get("name"), "sector": r.get("sector"), "price": price,
                    "cap": cap, "dollar_volume": price * vol})
    return out


async def _all_listed(db) -> list[dict]:
    """Every US stock on Nasdaq's public list over $30M and $0.50 (cached a day)."""
    hit = db.cache_get("us_all", 86400)
    if hit:
        return hit
    rows: list[dict] = []
    try:
        r = await net.get(NASDAQ_SCREENER, params={"tableonly": "true", "download": "true", "limit": 10000},
                          headers={"Accept": "application/json", "Origin": "https://www.nasdaq.com", "Referer": "https://www.nasdaq.com/"})
        rows = parse_screener(r.json(), min_cap=3e7, min_price=0.5, min_volume=100_000)
    except Exception as e:
        log.warning("Nasdaq stock list: %s (using the S&P 500 only)", e)
    db.cache_put("us_all", rows)
    return rows


async def broad_universe(db, limit: int = 1200) -> list[dict]:
    """Liquid US stocks over $300M and $3, most traded first."""
    rows = [r for r in await _all_listed(db) if r["cap"] >= 3e8 and r["price"] >= 3 and r["dollar_volume"] >= 9e5]
    return sorted(rows, key=lambda x: -x["dollar_volume"])[:limit]


def small_pool(rows: list[dict], limit: int = 600) -> list[dict]:
    """Cheap and small stocks for high-risk bets: $30M-$2B, $0.50-$20, and at least $1M traded a day so you can get out."""
    out = [r for r in rows if 3e7 <= r["cap"] <= 2e9 and 0.5 <= r["price"] <= 20 and r["dollar_volume"] >= 1e6]
    return sorted(out, key=lambda x: -x["dollar_volume"])[:limit]


async def small_universe(db, limit: int = 600) -> list[dict]:
    return small_pool(await _all_listed(db), limit)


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


async def metrics(db, sym: str, max_age: float = 86400) -> dict | None:
    key = f"metric:{sym}"
    hit = db.cache_get(key, max_age)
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


def swing_points(s: Score, m: dict, price: float | None = None) -> None:
    """Weeks-long trades: stocks already moving, with room to run and enough movement to be worth it."""
    r13 = m.get("13WeekPriceReturnDaily")
    rel = m.get("priceRelativeToS&P50013Week")
    r5 = m.get("5DayPriceReturnDaily")
    if r13 is not None and r13 >= 30:
        s.add(12, f"Strong 3-month run ({r13:+.0f}%)")
    elif r13 is not None and r13 >= 15:
        s.add(8, f"Up {r13:.0f}% in 3 months")
    elif r13 is not None and r13 <= -20:
        s.add(-10, f"Downtrend ({r13:+.0f}% in 3 months)")
    if rel is not None and rel >= 10:
        s.add(6, f"Beating the S&P 500 by {rel:.0f} points over 3 months")
    if r5 is not None and 2 <= r5 <= 12:
        s.add(4, f"Moving up this week ({r5:+.0f}%)")
    elif r5 is not None and r5 > 25:
        s.add(-6, f"Already up {r5:.0f}% this week: chasing it is risky")
    hi = m.get("52WeekHigh")
    if hi and price:
        near = price / hi
        if near >= 0.95:
            s.add(8, "Within 5% of its 52-week high (possible breakout)")
        elif near <= 0.6:
            s.add(-6, f"{(1 - near) * 100:.0f}% below its 52-week high")
    v10, v3m = m.get("10DayAverageTradingVolume"), m.get("3MonthAverageTradingVolume")
    if v10 and v3m and v10 / v3m >= 1.5:
        s.add(7, f"Trading volume up {v10 / v3m:.1f}x on normal (interest building)")
    beta = m.get("beta")
    if beta is not None and 1.2 <= beta <= 2.5:
        s.add(3, f"Moves enough to swing-trade (beta {beta:.1f})")
    elif beta is not None and beta < 0.7:
        s.add(-5, f"Moves slowly (beta {beta:.1f}): little to gain in weeks")
    elif beta is not None and beta > 3:
        s.add(-4, f"Extremely jumpy (beta {beta:.1f})")
    g = m.get("revenueGrowthTTMYoy")
    if g is not None and g >= 20:
        s.add(4, f"Revenue growing {g:.0f}% a year (fuel for the move)")
    margin = m.get("netProfitMarginTTM")
    if margin is not None and margin < 0:
        s.add(-3, "Losing money")
    cap = m.get("marketCapitalization")  # $ millions
    if cap is not None and 300 <= cap <= 10_000:
        s.add(3, "Small/mid-sized company: room to run")
    elif cap is not None and cap >= 200_000:
        s.add(-4, "Giant company: tends to move slowly")


def growth_points(s: Score, m: dict) -> None:
    """Months-long holds: fast growers with momentum."""
    g = m.get("revenueGrowthTTMYoy")
    if g is not None and g >= 30:
        s.add(12, f"Revenue growing {g:.0f}% a year")
    elif g is not None and g >= 15:
        s.add(7, f"Revenue growing {g:.0f}% a year")
    elif g is not None and g <= 0:
        s.add(-6, "Revenue not growing")
    eg = m.get("epsGrowthTTMYoy")
    if eg is not None and eg >= 25:
        s.add(5, f"Earnings per share growing {eg:.0f}% a year")
    r26 = m.get("26WeekPriceReturnDaily")
    if r26 is not None and r26 >= 20:
        s.add(8, f"Strong 6-month momentum ({r26:+.0f}%)")
    elif r26 is not None and r26 <= -25:
        s.add(-8, f"Falling: {r26:+.0f}% over 6 months")
    rel = m.get("priceRelativeToS&P50013Week")
    if rel is not None and rel >= 10:
        s.add(4, f"Beating the S&P 500 by {rel:.0f} points over 3 months")
    gm = m.get("grossMarginTTM")
    if gm is not None and gm >= 50:
        s.add(3, f"High gross margin ({gm:.0f}%)")
    margin = m.get("netProfitMarginTTM")
    if margin is not None and margin < -20:
        s.add(-6, "Losing a lot of money")
    pe = m.get("peTTM")
    if pe is not None and pe > 150:
        s.add(-4, f"Priced for perfection (P/E {pe:.0f})")
    cap = m.get("marketCapitalization")
    if cap is not None and cap <= 50_000:
        s.add(2, "Not yet a giant: more room to grow")


def spec_points(s: Score, m: dict, price: float | None = None) -> None:
    """Short, high-risk bets: cheap, small, volatile stocks where buying has suddenly picked up."""
    cap = m.get("marketCapitalization")  # $ millions
    if cap is not None and cap <= 500:
        s.add(10, "Tiny company: a little buying moves it a lot")
    elif cap is not None and cap <= 2_000:
        s.add(6, "Small company: room for a big move")
    elif cap is not None and cap <= 10_000:
        s.add(-4, "Mid-sized: big jumps are rarer")
    elif cap is not None:
        s.add(-25, "Too big for a high-risk bet")
    if price is not None and price < 5:
        s.add(6, f"Cheap shares (${price:.2f})")
    elif price is not None and price < 15:
        s.add(3, f"Low share price (${price:.2f})")
    v10, v3m = m.get("10DayAverageTradingVolume"), m.get("3MonthAverageTradingVolume")
    if v10 and v3m and v10 / v3m >= 2.5:
        s.add(14, f"Trading volume {v10 / v3m:.1f}x normal: something is happening")
    elif v10 and v3m and v10 / v3m >= 1.5:
        s.add(7, f"Trading volume up {v10 / v3m:.1f}x on normal")
    elif v10 and v3m and v10 / v3m < 0.8:
        s.add(-5, "Interest fading (volume below normal)")
    r5 = m.get("5DayPriceReturnDaily")
    if r5 is not None and 5 <= r5 <= 30:
        s.add(10, f"Breaking out this week ({r5:+.0f}%)")
    elif r5 is not None and r5 > 60:
        s.add(-8, f"Already up {r5:.0f}% this week: late, and these often fall back hard")
    elif r5 is not None and r5 <= -10:
        s.add(-6, f"Dropping this week ({r5:+.0f}%)")
    r13 = m.get("13WeekPriceReturnDaily")
    if r13 is not None and r13 >= 40:
        s.add(6, f"Big 3-month run ({r13:+.0f}%)")
    elif r13 is not None and r13 <= -40:
        s.add(-6, f"Sliding ({r13:+.0f}% in 3 months)")
    beta = m.get("beta")
    if beta is not None and beta >= 1.8:
        s.add(5, f"Very jumpy (beta {beta:.1f}): big swings both ways")
    elif beta is not None and beta < 0.8:
        s.add(-6, f"Too steady for a quick bet (beta {beta:.1f})")
    hi = m.get("52WeekHigh")
    if hi and price and price / hi >= 0.85:
        s.add(5, "Near its 52-week high: breakout territory")
    elif hi and price and price / hi <= 0.2:
        s.add(-5, "Down over 80% from its high")
    g = m.get("revenueGrowthTTMYoy")
    if g is not None and g >= 50:
        s.add(6, f"Revenue growing {g:.0f}% a year (a real story behind it)")
    margin = m.get("netProfitMarginTTM")
    if margin is not None and margin < -100:
        s.add(-4, "Burning cash fast: likely to sell new shares (dilution)")


def style_points(s: Score, m: dict, style: str, price: float | None = None) -> None:
    if style == "spec":
        spec_points(s, m, price)
    elif style == "swing":
        swing_points(s, m, price)
    elif style == "growth":
        growth_points(s, m)
    else:
        quality_points(s, m)


def screen_score(m: dict, style: str = "quality", price: float | None = None) -> tuple[int, list[str]]:
    s = Score()
    s.add(40, "Starting point (neutral)")
    style_points(s, m, style, price)
    return max(0, min(100, s.total)), s.why


SCAN_HOURS = 5  # start this long before the "ready by" time
SCAN_VERSION = 3  # 3: every US stock on Trading 212


def tz():
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(settings.timezone)
    except Exception:
        return dt.timezone.utc


def ready_by(db) -> str:
    v = db.get_kv("scan_ready_by") or "08:00"
    try:
        h, m = (int(x) for x in v.split(":"))
        return f"{h:02d}:{m:02d}"
    except ValueError:
        return "08:00"


def start_time(db, day: dt.date) -> dt.datetime:
    h, m = (int(x) for x in ready_by(db).split(":"))
    return dt.datetime.combine(day, dt.time(h, m), tz()) - dt.timedelta(hours=SCAN_HOURS)


def next_start(db, now: dt.datetime | None = None) -> dt.datetime:
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(tz())
    last = json.loads(db.get_kv("screen_json") or "{}")
    done_today = last.get("day") == now.date().isoformat() and last.get("v") == SCAN_VERSION
    today_start = start_time(db, now.date())
    if not done_today:
        return max(today_start, now)
    return start_time(db, now.date() + dt.timedelta(days=1))


def progress(db) -> dict:
    p = json.loads(db.get_kv("scan_progress") or "{}")
    if p.get("running") and dt.datetime.now().timestamp() - p.get("updated_at", 0) > 900:
        p["running"] = False  # the server restarted mid-scan; it resumes at the next check
        p["interrupted"] = True
    if p.get("running") and p.get("stage") == "numbers" and p.get("done") and p.get("total"):
        per = (dt.datetime.now().timestamp() - p["numbers_started_at"]) / max(1, p["done"] - p.get("cached", 0))
        left = (p["total"] - p["done"]) * per
        p["eta_s"] = round(left + 600)  # + scoring and reviewing the shortlists
    return p


def _progress(db, **kw) -> None:
    p = json.loads(db.get_kv("scan_progress") or "{}")
    p.update(kw, updated_at=dt.datetime.now().timestamp())
    db.set_kv("scan_progress", json.dumps(p))


async def us_universe(db) -> list[dict]:
    """Every US stock on Trading 212 that actually trades: listed on Nasdaq's stock list (NYSE, Nasdaq,
    NYSE American), at least $0.50 and $200k traded a day. Without a T212 key: the old lists."""
    listed = {r["symbol"]: r for r in await _all_listed(db)}
    with db.lock:
        on_t212 = [r["symbol"] for r in db.conn.execute(
            "SELECT DISTINCT symbol FROM t212 WHERE ticker LIKE '%\\_US\\_EQ' ESCAPE '\\' AND type='STOCK'").fetchall()]
    if on_t212 and listed:
        return [listed[s] for s in on_t212 if s in listed and listed[s]["dollar_volume"] >= 2e5]
    if on_t212:  # Nasdaq's list didn't load: scan every US stock on T212 anyway (no liquidity filter)
        log.warning("scan: Nasdaq stock list unavailable; scanning all %d US stocks on T212", len(on_t212))
        return [{"symbol": s, "name": None, "sector": None, "price": None} for s in on_t212]
    rows = {u["symbol"]: u for u in await broad_universe(db)}
    for u in await small_universe(db):
        rows.setdefault(u["symbol"], u)
    return list(rows.values())


async def run(db, force: bool = False) -> list:
    """The nightly full scan: company numbers for every US stock on T212, scored for every style, then the
    picks for every style rebuilt. Starts SCAN_HOURS before your "ready by" time (default 03:00 for 08:00).
    Resumes from cache if the server restarts."""
    if not settings.finnhub_key:
        return []
    now = dt.datetime.now(dt.timezone.utc)
    local = now.astimezone(tz())
    last = json.loads(db.get_kv("screen_json") or "{}")
    forced = force or db.get_kv("scan_force") == "1"
    done_today = (last.get("day") == local.date().isoformat() and last.get("v") == SCAN_VERSION
                  and all(st in (last.get("tops") or {}) for st in STYLES))
    if not forced and (done_today or local < start_time(db, local.date())):
        return []
    db.set_kv("scan_force", "0")
    net.LOW.set(True)  # this task only: app requests go first
    started = now.timestamp()
    _progress(db, running=True, stage="list", done=0, total=0, cached=0, started_at=started, forced=forced, missing=0)
    syms = {u["symbol"]: dict(u) for u in await us_universe(db)}
    for u in await universe(db):  # the S&P 500 always, even if a listing was missed
        syms.setdefault(u["symbol"], u)
    extra = [r["ticker"] for r in db.query("SELECT DISTINCT ticker FROM events WHERE ticker IS NOT NULL AND COALESCE(disclosed_on, traded_on, '') >= ?",
                                         ((now.date() - dt.timedelta(days=30)).isoformat(),))]
    extra += [t["ticker"] for t in journal.all_trades(db, include_archived=True)]
    extra += [s.strip().upper() for s in (db.get_kv("watchlist") or "").split(",") if s.strip()]
    for t in extra:
        if t and "." not in t:
            syms.setdefault(t, {"symbol": t, "name": None, "sector": None})
    total = len(syms)
    _progress(db, stage="numbers", total=total, numbers_started_at=dt.datetime.now().timestamp())
    results, missing, cached = [], 0, 0
    # A forced scan fetches fresh numbers (anything over an hour old); the nightly one reuses today's
    # numbers so a scan interrupted by a restart picks up where it stopped.
    fresh_for = 3600 if forced else 18 * 3600
    for i, (sym, u) in enumerate(syms.items(), 1):
        if db.cache_get(f"metric:{sym}", fresh_for) is not None:
            cached += 1
        m = await metrics(db, sym, fresh_for)
        if i % 10 == 0 or i == total:
            _progress(db, done=i, cached=cached, missing=missing)
        if not m:
            missing += 1
            continue
        mc = m.get("marketCapitalization")  # Finnhub reports $ millions
        price = u.get("price")
        tiny = (mc is not None and mc < 300) or (price is not None and price < 3)
        if mc is not None and mc < 30:
            continue
        row = {"ticker": sym, "name": u.get("name"), "sector": u.get("sector"), "price": price}
        for st in STYLES:
            if tiny and st != "spec":
                row[st] = {"score": 0, "reasons": []}  # small and cheap stocks only count as high-risk bets
                continue
            sc, why = screen_score(m, st, price)
            row[st] = {"score": sc, "reasons": why[1:]}
        results.append(row)
    _progress(db, stage="score")
    tops = {st: sorted(results, key=lambda r: -r[st]["score"])[:100] for st in STYLES}
    db.set_kv("screen_json", json.dumps({"day": local.date().isoformat(), "count": len(results), "v": SCAN_VERSION,
                                         "top": [dict(r, score=r["quality"]["score"], reasons=r["quality"]["reasons"]) for r in tops["quality"]],
                                         "tops": tops, "finished_at": dt.datetime.now().timestamp()}))
    log.info("scan: %d stocks scored (%d without numbers)", len(results), missing)
    _progress(db, stage="review")
    from . import picks
    await picks.build(db, local.date().isoformat())
    took = dt.datetime.now().timestamp() - started
    _progress(db, running=False, stage="done", finished_at=dt.datetime.now().timestamp(), took_s=round(took), count=len(results),
              missing=missing)
    db.set_kv("scan_last", json.dumps({"finished_at": dt.datetime.now().timestamp(), "took_s": round(took), "count": len(results),
                                       "universe": total, "missing": missing, "forced": forced}))
    return []


def has_style(db, style: str) -> bool:
    return bool(json.loads(db.get_kv("screen_json") or "{}").get("tops", {}).get(style))


def top(db, n: int = 25, style: str = "quality") -> list[dict]:
    data = json.loads(db.get_kv("screen_json") or "{}")
    if data.get("tops", {}).get(style):
        return [dict(r, score=r[style]["score"], reasons=r[style]["reasons"]) for r in data["tops"][style][:n]]
    return []  # no screen for this style yet: picks use trade signals until it runs
