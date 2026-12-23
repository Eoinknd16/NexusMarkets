"""Daily shortlist: up to 5 stocks worth a paper trade today.

Once a day (before the US open) it takes the stocks with the strongest buy signals from the last
30 days, runs the full Nexus review on each, and keeps only those that clear every bar:
  - review score of 60 or more
  - price $5 or more, and on Trading 212 when that's known
  - no results due within 7 days, no serious filing (restatement, delisting...) in 90 days
Fewer than 5 (or none) is a normal answer: it means nothing cleared the bar.

Every pick is saved with its price, so the app can show how past picks did against the S&P 500.
Not advice: it's a shortlist to paper-trade and check.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import time

from . import company, review, scorecard, screen
from .sources import market

log = logging.getLogger(__name__)
MAX_PICKS = 5
MIN_SCORE = 60
# Bump when scoring changes: a saved list built under older rules (or another style) is rebuilt at once,
# so the score on a pick always matches what the stock page shows.
RULES_VERSION = 6
# How often the list is rebuilt (set from the app). Hourly / 4-hourly only run on weekdays while the
# US market is open (13:30-21:00 UTC, from 13:00 to catch the open): nothing changes outside it.
INTERVALS = {"hourly": 3600, "4h": 4 * 3600, "daily": 86400, "weekly": 7 * 86400}
LABELS = {"hourly": "Every hour (market hours)", "4h": "Every 4 hours (market hours)", "daily": "Daily, before the US open", "weekly": "Weekly, Monday before the open"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS picks (
    day        TEXT NOT NULL,
    ticker     TEXT NOT NULL,
    rank       INTEGER NOT NULL,
    score      INTEGER NOT NULL,
    price      REAL,
    verdict    TEXT,
    reasons    TEXT,
    PRIMARY KEY (day, ticker)
);
"""


def ensure(db) -> None:
    with db.lock, db.conn:
        db.conn.executescript(SCHEMA)
    scorecard.ensure(db)


def max_picks(db) -> int:
    try:
        return max(1, min(10, int(db.get_kv("picks_max") or MAX_PICKS)))
    except ValueError:
        return MAX_PICKS


def min_score(db) -> int:
    try:
        return max(45, min(85, int(db.get_kv("picks_min_score") or MIN_SCORE)))
    except ValueError:
        return MIN_SCORE


def passes(rv: dict, c: dict, floor: int = MIN_SCORE, st: str = "swing") -> tuple[bool, str]:
    if rv["score"] < floor:
        return False, f"score {rv['score']} under {floor}"
    price = (c.get("quote") or {}).get("price")
    if st == "spec":
        if price is not None and price < 0.5:
            return False, "under $0.50"
        cap = c.get("market_cap")
        if cap is not None and cap > 1e10:
            return False, "too big for a high-risk bet"
    elif price is not None and price < 5:
        return False, "under $5"
    t = c.get("t212")
    if t is not None and not t.get("available"):
        return False, "not on Trading 212"
    e = c.get("earnings") or {}
    if e.get("date") and st != "spec":  # for a quick bet, results can be the reason to be in
        days = (dt.date.fromisoformat(e["date"]) - dt.date.today()).days
        if 0 <= days <= 7:
            return False, f"results in {days} days"
    for f in c.get("filings", []):
        if f.get("level") == "warn" and (dt.date.today() - dt.date.fromisoformat(f["filed"])).days <= 90:
            return False, f"serious filing: {f['what']}"
    return True, ""


def style(db) -> str:
    v = db.get_kv("picks_style") or "swing"
    return v if v in screen.STYLES else "swing"


def plan(st: str, price: float | None, beta: float | None) -> dict | None:
    """A simple practice plan: where to admit you're wrong, a target at twice that distance, and how long to give it.
    Rules of thumb for paper trading, not advice."""
    if not price:
        return None
    if st == "swing":
        stop = 0.10 if (beta or 1) >= 1.8 else 0.08
        return {"stop": round(price * (1 - stop), 2), "target": round(price * (1 + 2 * stop), 2),
                "stop_pct": -stop * 100, "target_pct": 2 * stop * 100, "horizon": "2 to 8 weeks"}
    if st == "spec":
        return {"stop": round(price * 0.8, 2 if price >= 1 else 3), "target": round(price * 1.6, 2 if price >= 1 else 3),
                "stop_pct": -20.0, "target_pct": 60.0, "horizon": "days to 3 weeks: small stake, stick to the stop"}
    if st == "growth":
        return {"stop": round(price * 0.85, 2), "target": round(price * 1.35, 2), "stop_pct": -15.0, "target_pct": 35.0,
                "horizon": "3 to 9 months"}
    return {"stop": None, "target": None, "stop_pct": None, "target_pct": None,
            "horizon": "years: check the business every quarter rather than the price"}


_build_lock = asyncio.Lock()


def progress(db) -> dict:
    p = json.loads(db.get_kv("picks_progress") or "{}")
    if p.get("running") and time.time() - p.get("updated_at", 0) > 600:
        p["running"] = False  # a build that died (server restart) doesn't count as running
    if p.get("running") and p.get("done") and p.get("total"):
        per = (time.time() - p["started_at"]) / p["done"]
        p["eta_s"] = round(per * (p["total"] - p["done"]))
    return p


def _set_progress(db, **kw) -> None:
    p = json.loads(db.get_kv("picks_progress") or "{}")
    p.update(kw, updated_at=time.time())
    db.set_kv("picks_progress", json.dumps(p))


def _candidates(db, st: str) -> tuple[list[str], dict[str, str], int, int]:
    since = (dt.date.today() - dt.timedelta(days=30)).isoformat()
    from_signals = [r["ticker"] for r in db.query(
        "SELECT ticker, MAX(score) AS s FROM events WHERE ticker IS NOT NULL AND side IN ('buy','new','add') "
        "AND COALESCE(disclosed_on, traded_on, '') >= ? GROUP BY ticker ORDER BY s DESC LIMIT 20", (since,))]
    from_screen = [r["ticker"] for r in screen.top(db, 40 if st == "spec" else 25, st)]
    if st == "spec":
        from_signals = from_signals[:8]  # insider/politician buys are mostly big companies: few fit a quick bet
    origin = {t: "signal" for t in from_signals}
    for t in from_screen:
        origin[t] = "both" if t in origin else "screen"
    return list(dict.fromkeys(from_signals + from_screen)), origin, len(from_screen), len(from_signals)


async def build(db, day: str | None = None) -> dict:
    """Scores the candidates for every style in one go, so switching style (or the score bar, or how many
    picks) in the app is instant. Returns the list for the current settings."""
    if _build_lock.locked():  # one build at a time; a second request just waits for it
        async with _build_lock:
            return view(db)
    async with _build_lock:
        return await _build(db, day)


async def _build(db, day: str | None) -> dict:
    from . import net
    net.LOW.set(True)  # background work: requests from the app go first
    day = day or dt.date.today().isoformat()
    plans = {st: _candidates(db, st) for st in screen.STYLES}
    total = sum(len(p[0]) for p in plans.values())
    started = time.time()
    _set_progress(db, running=True, done=0, total=total, started_at=started, style=None)
    done = 0
    all_out = {}
    for st in screen.STYLES:
        cands, origin, n_screen, n_signals = plans[st]
        _set_progress(db, style=st)
        scored = []
        for sym in cands:
            try:
                rv = await review.review(db, sym, st)
                c = await company.company(db, sym)
            except Exception as e:
                log.info("picks %s/%s: %s", st, sym, e)
                rv = None
            done += 1
            if done % 3 == 0 or done == total:
                _set_progress(db, done=done)
            if not rv:
                continue
            ok, why = passes(rv, c, 0, st)  # the score bar is applied when the list is shown
            price = (c.get("quote") or {}).get("price")
            beta = (c.get("price_stats") or {}).get("beta")
            scored.append({"ticker": sym, "name": rv.get("name"), "score": rv["score"], "verdict": rv["verdict"],
                           "origin": origin.get(sym), "price": price, "plan": plan(st, price, beta), "ok": ok, "why": why,
                           "tags": rv.get("tags") or [], "sector": c.get("industry"),
                           "volatility": (c.get("price_stats") or {}).get("volatility_pct"),
                           "reasons": [w for w in rv["breakdown"] if not w.startswith("+40")][:6]})
        scored.sort(key=lambda p: -p["score"])
        all_out[st] = {"scored": scored, "considered": len(cands), "from_screen": n_screen, "from_signals": n_signals,
                       "screen_has_style": screen.has_style(db, st)}
    db.set_kv("picks_all", json.dumps({"day": day, "built_at": time.time(), "rules": RULES_VERSION,
                                       "screen_day": json.loads(db.get_kv("screen_json") or "{}").get("day"), "styles": all_out}))
    out = view(db)
    floor, limit = min_score(db), max_picks(db)
    for st, part in all_out.items():  # every style's list feeds the per-signal scorecard
        scorecard.log_picks(db, day, st, [p for p in part["scored"] if p["ok"] and p["score"] >= floor][:limit])
    with db.lock, db.conn:
        for i, p in enumerate(out["picks"], 1):
            # One row per stock per day: the first time it's picked is the price its track record is judged from.
            db.conn.execute("INSERT OR IGNORE INTO picks(day,ticker,rank,score,price,verdict,reasons) VALUES(?,?,?,?,?,?,?)",
                            (day, p["ticker"], i, p["score"], p["price"], p["verdict"], json.dumps(p["reasons"])))
    _set_progress(db, running=False, done=total, finished_at=time.time(), took_s=round(time.time() - started))
    log.info("picks %s: %d candidates scored for %d styles in %.0fs", day, total, len(all_out), time.time() - started)
    return out


def view(db) -> dict:
    """Today's list for the current style, score bar and size, from the last build. Instant."""
    data = json.loads(db.get_kv("picks_all") or "{}")
    st, floor, limit = style(db), min_score(db), max_picks(db)
    part = (data.get("styles") or {}).get(st)
    if not part:
        out = {"day": data.get("day"), "picks": [], "pending": True, "style": st, "style_label": screen.STYLE_LABELS[st],
               "considered": 0, "rejected": []}
        db.set_kv("picks_today", json.dumps(out))
        return out
    chosen, rejected = [], []
    for p in part["scored"]:
        why = p["why"] if not p["ok"] else (f"score {p['score']} under {floor}" if p["score"] < floor else "")
        if why:
            rejected.append({"ticker": p["ticker"], "score": p["score"], "why": why})
        elif len(chosen) < limit:
            chosen.append({k: v for k, v in p.items() if k not in ("ok", "why")})
    out = {"day": data["day"], "picks": chosen, "considered": part["considered"], "rejected": rejected[:15],
           "built_at": data["built_at"], "used_screen": part["from_screen"] > 0, "from_screen": part["from_screen"],
           "from_signals": part["from_signals"], "style": st, "style_label": screen.STYLE_LABELS[st], "rules": data.get("rules"),
           "min_score": floor, "max_picks": limit, "screen_has_style": part["screen_has_style"], "screen_day": data.get("screen_day")}
    db.set_kv("picks_today", json.dumps(out))
    return out


def interval(db) -> str:
    v = db.get_kv("picks_interval") or "daily"
    return v if v in INTERVALS else "daily"


def is_due(now: dt.datetime, every: str, last: dict) -> bool:
    """now is UTC. last is the previous build ({"day", "built_at"}) or {}."""
    built = last.get("built_at") or 0
    weekday = now.weekday() < 5
    if every in ("hourly", "4h"):
        in_hours = weekday and 13 <= now.hour < 21
        return in_hours and now.timestamp() - built >= INTERVALS[every] - 300
    if every == "weekly":
        if not built:
            return now.hour >= 12
        last_week = dt.datetime.fromtimestamp(built, dt.timezone.utc).isocalendar()[:2]
        new_week_monday = now.isocalendar()[:2] != last_week and now.weekday() == 0 and now.hour >= 12
        return new_week_monday or (now.timestamp() - built > 8 * 86400)  # catch up if Monday was missed
    return last.get("day") != now.date().isoformat() and now.hour >= 12


def next_run(now: dt.datetime, every: str, last: dict) -> float | None:
    """Rough time of the next rebuild, for the app to show."""
    built = last.get("built_at") or 0
    t = now.replace(minute=0, second=0, microsecond=0)
    for _ in range(24 * 9):
        t += dt.timedelta(hours=1)
        if every in ("hourly", "4h"):
            if t.weekday() < 5 and 13 <= t.hour < 21 and t.timestamp() - built >= INTERVALS[every] - 300:
                return t.timestamp()
        elif every == "weekly":
            if t.weekday() == 0 and t.hour == 12:
                return t.timestamp()
        elif t.hour == 12:
            return t.timestamp()
    return None


def is_stale(db) -> bool:
    data = json.loads(db.get_kv("picks_all") or "{}")
    if not data:
        return bool(db.get_kv("picks_today"))  # an old single-style list: rebuild in the new format
    part = (data.get("styles") or {}).get(style(db))
    return (data.get("rules") != RULES_VERSION or part is None
            # built before the market-wide screen had this style: redo once it has
            or (part.get("screen_has_style") is False and screen.has_style(db, style(db))))


async def daily_job(db) -> list:
    """Runs every 10 minutes; rebuilds the lists when the chosen interval says so."""
    now = dt.datetime.now(dt.timezone.utc)
    last = json.loads(db.get_kv("picks_all") or db.get_kv("picks_today") or "{}")
    if is_stale(db) or is_due(now, interval(db), last):
        await build(db, now.date().isoformat())
    return []


def todays_pick(db, sym: str) -> dict | None:
    """The saved pick for this stock in the current list, so the stock page can explain a score that has moved since."""
    last = json.loads(db.get_kv("picks_today") or "{}")
    for p in last.get("picks", []):
        if p["ticker"].upper() == sym.upper():
            return {"day": last.get("day"), "score": p["score"], "built_at": last.get("built_at"), "style": last.get("style")}
    return None


async def history(db, days: int = 120) -> dict:
    """How past picks did since the day they were picked, against the S&P 500."""
    since = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    with db.lock:
        rows = [dict(r) for r in db.conn.execute("SELECT * FROM picks WHERE day >= ? ORDER BY day DESC, rank", (since,)).fetchall()]
    bench = await market.chart(db, "SPY", "2y", live=False)
    # Each stock's prices once (a stock picked on many days was looked up again every time), a few side by side.
    gate = asyncio.Semaphore(4)

    async def one(sym):
        async with gate:
            try:
                return sym, await market.chart(db, sym, "2y", live=False)
            except Exception as e:
                log.info("picks history %s: %r", sym, e)
                return sym, None
    charts = dict(await asyncio.gather(*(one(s) for s in {r["ticker"] for r in rows})))
    out = []
    for r in rows:
        c = charts.get(r["ticker"])
        start = market.close_on(c["series"], r["day"]) if c else None
        now = c["price"] if c else None
        ret = (now / start - 1) * 100 if (now and start) else None
        b = None
        if bench:
            b0 = market.close_on(bench["series"], r["day"])
            if b0:
                b = (bench["price"] / b0 - 1) * 100
        out.append({"day": r["day"], "ticker": r["ticker"], "score": r["score"], "price": r["price"],
                    "return_pct": round(ret, 2) if ret is not None else None, "spy_pct": round(b, 2) if b is not None else None,
                    "reasons": json.loads(r["reasons"] or "[]")})
    judged = [p for p in out if p["return_pct"] is not None and p["day"] <= (dt.date.today() - dt.timedelta(days=7)).isoformat()]
    beat = [p for p in judged if p["spy_pct"] is not None and p["return_pct"] > p["spy_pct"]]
    avg = round(sum(p["return_pct"] for p in judged) / len(judged), 2) if judged else None
    avg_spy = round(sum(p["spy_pct"] for p in judged if p["spy_pct"] is not None) / max(1, len([p for p in judged if p["spy_pct"] is not None])), 2) if judged else None
    return {"history": out, "judged": len(judged), "beat_spy": len(beat), "avg_return_pct": avg, "avg_spy_pct": avg_spy}
