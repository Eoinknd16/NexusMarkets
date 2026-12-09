"""Per-signal scorecard: how picks carrying each signal did against the S&P 500, and slow auto-tuning.

Every style's picks are logged once per day with the signals (tags) that scored them. After 30 or 90 days
each logged pick is judged against SPY over the same dates. Once a signal has 20+ judged picks, a monthly
job nudges its points by at most 2 (and at most 8 in total), so one lucky or unlucky run can't swing scores.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import statistics
import time

from .scoring import Score
from .sources import market

log = logging.getLogger(__name__)

LABELS = {
    "insider_cluster": "Insider clusters (2+ insiders)",
    "insider_opportunistic": "Opportunistic insider buys",
    "insider_exec": "Executive insider buys",
    "insider": "Single insider buys",
    "earnings_beat": "Earnings beat + drift",
    "analyst_up": "Analyst upgrades",
    "congress": "Congress buys",
    "fund": "Big-fund buys (13F)",
    "trump": "Trump filings",
    "screen_spec": "High-risk screen",
    "screen_swing": "Momentum (swing screen)",
    "screen_growth": "Growth screen",
    "screen_quality": "Quality screen",
}
MIN_JUDGED = 20
STEP, CAP = 2, 8

SCHEMA = """
CREATE TABLE IF NOT EXISTS pick_log (
    day TEXT NOT NULL, style TEXT NOT NULL, ticker TEXT NOT NULL, score INTEGER, price REAL, tags TEXT,
    PRIMARY KEY (day, style, ticker)
);
"""


def ensure(db) -> None:
    with db.lock, db.conn:
        db.conn.executescript(SCHEMA)


def log_picks(db, day: str, style: str, picks: list[dict]) -> None:
    with db.lock, db.conn:
        for p in picks:
            if p.get("price"):
                db.conn.execute("INSERT OR IGNORE INTO pick_log(day,style,ticker,score,price,tags) VALUES(?,?,?,?,?,?)",
                                (day, style, p["ticker"], p["score"], p["price"], json.dumps(p.get("tags") or [])))


def settings(db) -> dict:
    return {"autotune": (db.get_kv("autotune") or "on") == "on", "weights": json.loads(db.get_kv("signal_weights") or "{}"),
            "changes": json.loads(db.get_kv("signal_weight_log") or "[]")[-30:]}


def apply_tuning(db, s: Score) -> None:
    if (db.get_kv("autotune") or "on") != "on":
        return
    w = json.loads(db.get_kv("signal_weights") or "{}")
    for t in list(s.tags):
        adj = int(w.get(t, 0))
        if adj:
            s.add(adj, f"Auto-tune: {LABELS.get(t, t).lower()} have {'beaten' if adj > 0 else 'trailed'} the S&P 500 in your results")


def judge(rows: list[dict], series: dict[str, list], bench: list | None, horizon: int, today: dt.date | None = None) -> list[dict]:
    """Each pick's return and excess over SPY, `horizon` days after it was picked (or up to today if sooner
    but at least 7 days old)."""
    today = today or dt.date.today()
    out = []
    for r in rows:
        d0 = dt.date.fromisoformat(r["day"])
        if (today - d0).days < 7:
            continue
        end = min(today, d0 + dt.timedelta(days=horizon)).isoformat()
        s = series.get(r["ticker"])
        a = r["price"] or (market.close_on(s, r["day"]) if s else None)
        z = market.close_on(s, end) if s else None
        if not a or not z:
            continue
        ret = (z / a - 1) * 100
        ex = None
        if bench:
            ba, bz = market.close_on(bench, r["day"]), market.close_on(bench, end)
            if ba and bz:
                ex = ret - (bz / ba - 1) * 100
        out.append({**r, "ret": ret, "excess": ex, "full": (today - d0).days >= horizon})
    return out


def summarise(judged: list[dict]) -> dict:
    exs = [j["excess"] for j in judged if j["excess"] is not None]
    rets = [j["ret"] for j in judged]
    wins = [x for x in rets if x > 0]
    losses = [x for x in rets if x <= 0]
    return {"n": len(judged), "avg_excess": round(statistics.mean(exs), 2) if exs else None,
            "beat_pct": round(100 * sum(1 for x in exs if x > 0) / len(exs)) if exs else None,
            "avg_win": round(statistics.mean(wins), 1) if wins else None, "avg_loss": round(statistics.mean(losses), 1) if losses else None,
            "worst": round(min(rets), 1) if rets else None, "enough": len(judged) >= MIN_JUDGED}


async def build(db, horizon: int = 90, days: int = 365) -> dict:
    since = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    with db.lock:
        rows = [dict(r) for r in db.conn.execute("SELECT * FROM pick_log WHERE day >= ?", (since,)).fetchall()]
    # One entry per stock per day across styles, so a stock picked by 3 styles isn't counted 3 times overall.
    series = {}
    for t in {r["ticker"] for r in rows}:
        c = await market.chart(db, t, "2y", live=False)
        if c and c.get("series"):
            series[t] = c["series"]
    b = await market.chart(db, "SPY", "2y", live=False)
    judged = judge(rows, series, b["series"] if b else None, horizon)
    for j in judged:
        j["tags"] = json.loads(j.get("tags") or "[]")
    overall_rows = {(j["day"], j["ticker"]): j for j in judged}.values()
    out = {"horizon": horizon, "overall": summarise(list(overall_rows)), "signals": [], "styles": []}
    tags = sorted({t for j in judged for t in j["tags"]})
    for t in tags:
        out["signals"].append({"tag": t, "label": LABELS.get(t, t), **summarise([j for j in judged if t in j["tags"]])})
    out["signals"].sort(key=lambda x: -(x["avg_excess"] if x["avg_excess"] is not None else -999))
    for st in ("spec", "swing", "growth", "quality"):
        sub = [j for j in judged if j["style"] == st]
        if sub:
            out["styles"].append({"style": st, **summarise(sub)})
    out.update(settings(db))
    out["labels"] = LABELS
    return out


async def tune(db) -> list:
    """Monthly: nudge each signal with enough judged picks towards how it has actually done."""
    month = dt.date.today().strftime("%Y-%m")
    if db.get_kv("autotune_month") == month or (db.get_kv("autotune") or "on") != "on":
        return []
    card = await build(db, 90)
    w = json.loads(db.get_kv("signal_weights") or "{}")
    changes = json.loads(db.get_kv("signal_weight_log") or "[]")
    for sig in card["signals"]:
        if not sig["enough"] or sig["avg_excess"] is None:
            continue
        step = max(-STEP, min(STEP, round(sig["avg_excess"] / 3)))
        new = max(-CAP, min(CAP, int(w.get(sig["tag"], 0)) + step))
        if new != w.get(sig["tag"], 0):
            changes.append({"at": time.time(), "tag": sig["tag"], "label": sig["label"], "from": w.get(sig["tag"], 0), "to": new,
                            "why": f"{sig['n']} picks averaged {sig['avg_excess']:+.1f}% vs the S&P 500 after 90 days"})
            w[sig["tag"]] = new
    db.set_kv("signal_weights", json.dumps(w))
    db.set_kv("signal_weight_log", json.dumps(changes[-100:]))
    db.set_kv("autotune_month", month)
    log.info("autotune: %s", w)
    return []
