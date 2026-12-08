"""Your watchlist: stocks you're interested in, scored daily so you can see the trend,
with alerts when something new happens.

Every 30 minutes: new insider/politician/fund/Trump trades in a watched stock, big price moves.
Once a day (after 12:30 UTC, and straight away when you add a stock): a Nexus review score snapshot,
new important company filings, results coming up within a week, score jumps of 10+ points.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import time

from . import company, review
from .sources import market

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS watch (
    ticker      TEXT PRIMARY KEY,
    added_on    TEXT NOT NULL,
    added_price REAL,
    note        TEXT,
    last_event  REAL NOT NULL DEFAULT 0,
    last_filing TEXT NOT NULL DEFAULT '',
    last_move   TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS watch_scores (
    ticker   TEXT NOT NULL,
    day      TEXT NOT NULL,
    score    INTEGER NOT NULL,
    price    REAL,
    verdict  TEXT,
    breakdown TEXT,
    PRIMARY KEY (ticker, day)
);
CREATE TABLE IF NOT EXISTS watch_alerts (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker  TEXT NOT NULL,
    at      REAL NOT NULL,
    kind    TEXT NOT NULL,   -- signal | filing | earnings | move | score
    level   TEXT NOT NULL,   -- warn | watch | good | info
    text    TEXT NOT NULL,
    url     TEXT
);
CREATE INDEX IF NOT EXISTS ix_watch_alerts_at ON watch_alerts(at);
"""


def ensure(db) -> None:
    with db.lock, db.conn:
        db.conn.executescript(SCHEMA)


def _rows(db, sql: str, args: tuple = ()) -> list[dict]:
    with db.lock:
        return [dict(r) for r in db.conn.execute(sql, args).fetchall()]


def _exec(db, sql: str, args: tuple = ()) -> int:
    with db.lock, db.conn:
        return db.conn.execute(sql, args).rowcount


def alert(db, ticker: str, kind: str, level: str, text: str, url: str | None = None) -> None:
    _exec(db, "INSERT INTO watch_alerts(ticker,at,kind,level,text,url) VALUES(?,?,?,?,?,?)", (ticker, time.time(), kind, level, text, url))


def tickers(db) -> list[str]:
    return [r["ticker"] for r in _rows(db, "SELECT ticker FROM watch ORDER BY added_on")]


async def add(db, ticker: str, note: str | None = None) -> dict:
    t = ticker.upper().strip()
    c = await market.chart(db, t, "2y")
    price = c["price"] if c else None
    _exec(db, "INSERT OR IGNORE INTO watch(ticker,added_on,added_price,note,last_event) VALUES(?,?,?,?,?)",
          (t, dt.date.today().isoformat(), price, note, time.time()))
    await snapshot(db, t, first=True)
    return {"ticker": t, "added_price": price}


def remove(db, ticker: str) -> bool:
    t = ticker.upper().strip()
    n = _exec(db, "DELETE FROM watch WHERE ticker=?", (t,))
    _exec(db, "DELETE FROM watch_scores WHERE ticker=?", (t,))
    _exec(db, "DELETE FROM watch_alerts WHERE ticker=?", (t,))
    return n > 0


async def snapshot(db, t: str, first: bool = False) -> None:
    """Today's score, plus the once-a-day checks (filings, results, score jumps)."""
    today = dt.date.today().isoformat()
    rv = await review.review(db, t)
    c = await company.company(db, t)
    price = (c.get("quote") or {}).get("price")
    prev = _rows(db, "SELECT score FROM watch_scores WHERE ticker=? AND day<? ORDER BY day DESC LIMIT 1", (t, today))
    _exec(db, "INSERT OR REPLACE INTO watch_scores(ticker,day,score,price,verdict,breakdown) VALUES(?,?,?,?,?,?)",
          (t, today, rv["score"], price, rv["verdict"], json.dumps(rv["breakdown"])))
    if first:
        newest = max((f["filed"] for f in c.get("filings", [])), default="")
        _exec(db, "UPDATE watch SET last_filing=? WHERE ticker=?", (newest, t))
        return
    if prev and abs(rv["score"] - prev[0]["score"]) >= 10:
        up = rv["score"] > prev[0]["score"]
        alert(db, t, "score", "good" if up else "watch",
              f"Nexus score {'rose' if up else 'fell'} from {prev[0]['score']} to {rv['score']}: {rv['verdict']}")
    w = _rows(db, "SELECT last_filing FROM watch WHERE ticker=?", (t,))
    last_filing = w[0]["last_filing"] if w else ""
    for f in sorted(c.get("filings", []), key=lambda f: f["filed"]):
        if f["filed"] > last_filing and f["form"] in ("8-K", "8-K/A", "10-Q", "10-K", "S-3", "424B5", "SC 13D"):
            alert(db, t, "filing", f["level"], f"New filing: {f['what']} ({f['form']}, {f['filed']})", f.get("url"))
    newest = max((f["filed"] for f in c.get("filings", [])), default=last_filing)
    _exec(db, "UPDATE watch SET last_filing=? WHERE ticker=?", (max(newest, last_filing), t))
    e = c.get("earnings") or {}
    if e.get("date"):
        days = (dt.date.fromisoformat(e["date"]) - dt.date.today()).days
        if days in (7, 1):
            alert(db, t, "earnings", "watch", f"Results due {'tomorrow' if days == 1 else 'in a week'} ({e['date']}"
                  + ("" if e.get("confirmed") else ", estimated") + ")")


async def frequent(db, t: str) -> None:
    """New trades by insiders/politicians/funds, and big price moves."""
    w = _rows(db, "SELECT * FROM watch WHERE ticker=?", (t,))
    if not w:
        return
    w = w[0]
    new = db.query("SELECT * FROM events WHERE ticker=? AND created_at > ? ORDER BY created_at", (t, w["last_event"]))
    for e in new:
        lvl = "good" if e["side"] in ("buy", "new", "add") else "info"
        alert(db, t, "signal", lvl, f"{e['title']} (score {e['score']})", e.get("url"))
    if new:
        _exec(db, "UPDATE watch SET last_event=? WHERE ticker=?", (max(e["created_at"] for e in new), t))
    c = await market.chart(db, t, "2y")
    if c and c.get("price") and c.get("prev_close"):
        move = (c["price"] / c["prev_close"] - 1) * 100
        today = dt.date.today().isoformat()
        if abs(move) >= 8 and w["last_move"] != today:
            alert(db, t, "move", "watch", f"{'Up' if move > 0 else 'Down'} {abs(move):.1f}% today. Check the headlines for why.")
            _exec(db, "UPDATE watch SET last_move=? WHERE ticker=?", (today, t))


async def run(db) -> list:
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date().isoformat()
    for t in tickers(db):
        try:
            await frequent(db, t)
            done = _rows(db, "SELECT 1 FROM watch_scores WHERE ticker=? AND day=?", (t, today))
            if not done and (now.hour, now.minute) >= (12, 30):
                await snapshot(db, t)
        except Exception as e:
            log.info("watch %s: %s", t, e)
    return []


async def listing(db) -> dict:
    out = []
    since = (dt.date.today() - dt.timedelta(days=90)).isoformat()
    for w in _rows(db, "SELECT * FROM watch ORDER BY added_on DESC"):
        t = w["ticker"]
        hist = _rows(db, "SELECT day, score, price FROM watch_scores WHERE ticker=? AND day>=? ORDER BY day", (t, since))
        last = _rows(db, "SELECT verdict, breakdown FROM watch_scores WHERE ticker=? ORDER BY day DESC LIMIT 1", (t,))
        c = await market.chart(db, t, "2y")
        price = c["price"] if c else None
        day = (c["price"] / c["prev_close"] - 1) * 100 if (c and c.get("price") and c.get("prev_close")) else None
        alerts = _rows(db, "SELECT * FROM watch_alerts WHERE ticker=? ORDER BY at DESC LIMIT 5", (t,))
        out.append({
            "ticker": t, "added_on": w["added_on"], "added_price": w["added_price"], "note": w["note"],
            "price": price, "day_pct": round(day, 2) if day is not None else None,
            "since_added_pct": round((price / w["added_price"] - 1) * 100, 2) if (price and w["added_price"]) else None,
            "score": hist[-1]["score"] if hist else None,
            "score_change": (hist[-1]["score"] - hist[-2]["score"]) if len(hist) >= 2 else None,
            "score_history": [{"day": h["day"], "score": h["score"]} for h in hist],
            "verdict": last[0]["verdict"] if last else None,
            "breakdown": json.loads(last[0]["breakdown"] or "[]") if last else [],
            "alerts": alerts,
        })
    return {"items": out}


def alerts_since(db, since: float) -> list[dict]:
    return _rows(db, "SELECT * FROM watch_alerts WHERE at > ? ORDER BY at", (since,))
