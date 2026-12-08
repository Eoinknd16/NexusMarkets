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

import datetime as dt
import json
import logging
import time

from . import company, review
from .sources import market

log = logging.getLogger(__name__)
MAX_PICKS = 5
MIN_SCORE = 60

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


def passes(rv: dict, c: dict) -> tuple[bool, str]:
    if rv["score"] < MIN_SCORE:
        return False, f"score {rv['score']} under {MIN_SCORE}"
    price = (c.get("quote") or {}).get("price")
    if price is not None and price < 5:
        return False, "under $5"
    t = c.get("t212")
    if t is not None and not t.get("available"):
        return False, "not on Trading 212"
    e = c.get("earnings") or {}
    if e.get("date"):
        days = (dt.date.fromisoformat(e["date"]) - dt.date.today()).days
        if 0 <= days <= 7:
            return False, f"results in {days} days"
    for f in c.get("filings", []):
        if f.get("level") == "warn" and (dt.date.today() - dt.date.fromisoformat(f["filed"])).days <= 90:
            return False, f"serious filing: {f['what']}"
    return True, ""


async def build(db, day: str | None = None) -> dict:
    day = day or dt.date.today().isoformat()
    since = (dt.date.today() - dt.timedelta(days=30)).isoformat()
    cands = [r["ticker"] for r in db.query(
        "SELECT ticker, MAX(score) AS s FROM events WHERE ticker IS NOT NULL AND side IN ('buy','new','add') "
        "AND COALESCE(disclosed_on, traded_on, '') >= ? GROUP BY ticker ORDER BY s DESC LIMIT 30", (since,))]
    chosen, rejected = [], []
    for sym in cands:
        try:
            rv = await review.review(db, sym)
            c = await company.company(db, sym)
        except Exception as e:
            log.info("picks %s: %s", sym, e)
            continue
        ok, why = passes(rv, c)
        if ok:
            chosen.append({"ticker": sym, "name": rv.get("name"), "score": rv["score"], "verdict": rv["verdict"],
                           "price": (c.get("quote") or {}).get("price"),
                           "reasons": [w for w in rv["breakdown"] if not w.startswith("+40")][:6]})
        else:
            rejected.append({"ticker": sym, "score": rv["score"], "why": why})
    chosen.sort(key=lambda p: -p["score"])
    chosen = chosen[:MAX_PICKS]
    with db.lock, db.conn:
        db.conn.execute("DELETE FROM picks WHERE day=?", (day,))
        for i, p in enumerate(chosen, 1):
            db.conn.execute("INSERT INTO picks(day,ticker,rank,score,price,verdict,reasons) VALUES(?,?,?,?,?,?,?)",
                            (day, p["ticker"], i, p["score"], p["price"], p["verdict"], json.dumps(p["reasons"])))
    out = {"day": day, "picks": chosen, "considered": len(cands), "rejected": rejected[:15], "built_at": time.time()}
    db.set_kv("picks_today", json.dumps(out))
    log.info("picks %s: %d of %d", day, len(chosen), len(cands))
    return out


async def daily_job(db) -> list:
    """Runs often; builds once a day after 12:00 UTC (before the 14:30 UTC US open)."""
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date().isoformat()
    cur = json.loads(db.get_kv("picks_today") or "{}")
    if cur.get("day") != today and now.hour >= 12:
        await build(db, today)
    return []


async def history(db, days: int = 120) -> dict:
    """How past picks did since the day they were picked, against the S&P 500."""
    since = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    with db.lock:
        rows = [dict(r) for r in db.conn.execute("SELECT * FROM picks WHERE day >= ? ORDER BY day DESC, rank", (since,)).fetchall()]
    bench = await market.chart(db, "SPY", "2y", live=False)
    out = []
    for r in rows:
        c = await market.chart(db, r["ticker"], "2y", live=False)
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
