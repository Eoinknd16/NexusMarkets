"""Your own trades: log them, see how each one does over time, and learn which signals work for you.

Buys and sells are matched first-in, first-out per ticker. Returns are % in the stock's
own currency (EUR/USD exchange moves on a T212 euro account aren't included), and every
position is compared with the S&P 500 (SPY) over the same dates.
"""
from __future__ import annotations

import datetime as dt
import statistics
import time
from collections import defaultdict, deque
from typing import Any

from .sources import market

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker      TEXT NOT NULL,
    side        TEXT NOT NULL CHECK (side IN ('buy','sell')),
    qty         REAL NOT NULL CHECK (qty > 0),
    price       REAL NOT NULL CHECK (price > 0),
    currency    TEXT,
    fees        REAL NOT NULL DEFAULT 0,
    traded_on   TEXT NOT NULL,
    signal      TEXT NOT NULL DEFAULT 'own',   -- congress | insider | fund | trump | own | news | other
    event_id    TEXT,                          -- the feed item that prompted it, if any
    note        TEXT,
    created_at  REAL NOT NULL
);
"""

SIGNALS = ("congress", "insider", "fund", "trump", "news", "own", "other")
BENCH = "SPY"


def ensure(db) -> None:
    with db.lock, db.conn:
        db.conn.executescript(SCHEMA)


def add(db, t: dict) -> int:
    with db.lock, db.conn:
        cur = db.conn.execute(
            "INSERT INTO trades(ticker,side,qty,price,currency,fees,traded_on,signal,event_id,note,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (t["ticker"].upper().strip(), t["side"], t["qty"], t["price"], t.get("currency"), t.get("fees") or 0,
             t["traded_on"], t.get("signal") or "own", t.get("event_id"), t.get("note"), time.time()))
        return cur.lastrowid


def update(db, trade_id: int, t: dict) -> bool:
    with db.lock, db.conn:
        cur = db.conn.execute(
            "UPDATE trades SET ticker=?,side=?,qty=?,price=?,currency=?,fees=?,traded_on=?,signal=?,event_id=?,note=? WHERE id=?",
            (t["ticker"].upper().strip(), t["side"], t["qty"], t["price"], t.get("currency"), t.get("fees") or 0,
             t["traded_on"], t.get("signal") or "own", t.get("event_id"), t.get("note"), trade_id))
        return cur.rowcount > 0


def delete(db, trade_id: int) -> bool:
    with db.lock, db.conn:
        return db.conn.execute("DELETE FROM trades WHERE id=?", (trade_id,)).rowcount > 0


def all_trades(db) -> list[dict]:
    with db.lock:
        return [dict(r) for r in db.conn.execute("SELECT * FROM trades ORDER BY traded_on, id").fetchall()]


# ---- matching ------------------------------------------------------------------------

def match_fifo(trades: list[dict]) -> tuple[list[dict], list[dict], list[str]]:
    """-> (closed round trips, open lots, warnings)."""
    lots: dict[str, deque] = defaultdict(deque)
    closed, warnings = [], []
    for t in sorted(trades, key=lambda x: (x["traded_on"], x["id"])):
        q = lots[t["ticker"]]
        if t["side"] == "buy":
            q.append({"trade_id": t["id"], "ticker": t["ticker"], "qty": t["qty"], "price": t["price"],
                      "opened": t["traded_on"], "signal": t["signal"], "event_id": t.get("event_id"),
                      "fee_per_unit": (t.get("fees") or 0) / t["qty"], "currency": t.get("currency"),
                      "note": t.get("note")})
            continue
        left = t["qty"]
        sell_fee_unit = (t.get("fees") or 0) / t["qty"]
        while left > 1e-9 and q:
            lot = q[0]
            take = min(left, lot["qty"])
            pnl = (t["price"] - lot["price"]) * take - (lot["fee_per_unit"] + sell_fee_unit) * take
            closed.append({
                "ticker": t["ticker"], "buy_id": lot["trade_id"], "sell_id": t["id"], "qty": take,
                "entry": lot["price"], "exit": t["price"], "opened": lot["opened"], "closed": t["traded_on"],
                "days": _days(lot["opened"], t["traded_on"]), "return_pct": (t["price"] / lot["price"] - 1) * 100,
                "pnl": pnl, "signal": lot["signal"], "event_id": lot["event_id"], "currency": lot["currency"],
                "status": "closed",
            })
            lot["qty"] -= take
            left -= take
            if lot["qty"] <= 1e-9:
                q.popleft()
        if left > 1e-9:
            warnings.append(f"Sold {left:g} more {t['ticker']} on {t['traded_on']} than the journal shows you holding. "
                            "Add the earlier buy so the numbers line up.")
    open_lots = [dict(l, status="open") for q in lots.values() for l in q if l["qty"] > 1e-9]
    return closed, open_lots, warnings


def _days(a: str, b: str) -> int:
    try:
        return (dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days
    except ValueError:
        return 0


# ---- report --------------------------------------------------------------------------

async def _bench_return(db, start: str, end: str | None) -> float | None:
    c = await market.chart(db, BENCH, "5y", max_age=6 * 3600)
    if not c:
        return None
    a = market.close_on(c["series"], start)
    b = market.close_on(c["series"], end) if end else c["price"]
    if not a or not b:
        return None
    return (b / a - 1) * 100


async def report(db) -> dict[str, Any]:
    trades = all_trades(db)
    closed, open_lots, warnings = match_fifo(trades)
    today = dt.date.today().isoformat()

    for lot in open_lots:
        c = await market.chart(db, lot["ticker"], "5y")
        now = c["price"] if c else None
        lot["price_now"] = now
        lot["days"] = _days(lot["opened"], today)
        lot["return_pct"] = (now / lot["price"] - 1) * 100 if now else None
        lot["pnl"] = (now - lot["price"]) * lot["qty"] - lot["fee_per_unit"] * lot["qty"] if now else None
        lot["series"] = [p for p in (c["series"] if c else []) if p[0] >= lot["opened"]][-120:]
    for p in closed + open_lots:
        b = await _bench_return(db, p["opened"], p.get("closed"))
        p["spy_pct"] = round(b, 2) if b is not None else None
        p["vs_spy_pct"] = round(p["return_pct"] - b, 2) if (b is not None and p.get("return_pct") is not None) else None
        if p.get("return_pct") is not None:
            p["return_pct"] = round(p["return_pct"], 2)
        if p.get("pnl") is not None:
            p["pnl"] = round(p["pnl"], 2)

    # Lag between a signal being disclosed and you acting on it.
    events = {}
    ids = [p["event_id"] for p in closed + open_lots if p.get("event_id")]
    if ids:
        q = ",".join("?" * len(ids))
        events = {r["id"]: r for r in db.query(f"SELECT id, disclosed_on, title FROM events WHERE id IN ({q})", tuple(ids))}
    for p in closed + open_lots:
        ev = events.get(p.get("event_id"))
        if ev and ev.get("disclosed_on"):
            p["signal_title"] = ev["title"]
            p["days_after_signal"] = _days(ev["disclosed_on"], p["opened"])

    positions = closed + open_lots
    by_signal = {}
    for sig in SIGNALS:
        ps = [p for p in positions if p["signal"] == sig and p.get("return_pct") is not None]
        if ps:
            by_signal[sig] = _stats(ps)
    priced = [p for p in positions if p.get("return_pct") is not None]
    overall = _stats(priced) if priced else None
    return {
        "trades": trades, "closed": closed, "open": open_lots, "warnings": warnings,
        "overall": overall, "by_signal": by_signal,
        "insights": insights(positions, by_signal, db.get_kv("signal_stats_json")),
        "note": "Returns are % moves in the stock's own currency; currency swings on your T212 account aren't included.",
    }


def _stats(ps: list[dict]) -> dict[str, Any]:
    ps = [p for p in ps if p.get("return_pct") is not None]
    if not ps:
        return {}
    rets = [p["return_pct"] for p in ps]
    closed = [p for p in ps if p["status"] == "closed"]
    vs = [p["vs_spy_pct"] for p in ps if p.get("vs_spy_pct") is not None]
    return {
        "positions": len(ps), "closed": len(closed), "open": len(ps) - len(closed),
        "win_rate_pct": round(100 * sum(1 for r in rets if r > 0) / len(rets), 1),
        "avg_return_pct": round(statistics.mean(rets), 2),
        "median_return_pct": round(statistics.median(rets), 2),
        "avg_vs_spy_pct": round(statistics.mean(vs), 2) if vs else None,
        "beat_spy": sum(1 for v in vs if v > 0), "beat_spy_of": len(vs),
        "avg_days_held": round(statistics.mean(p["days"] for p in ps), 1),
        "pnl": round(sum(p["pnl"] or 0 for p in ps), 2),
        "best": max(ps, key=lambda p: p["return_pct"])["ticker"],
        "worst": min(ps, key=lambda p: p["return_pct"])["ticker"],
    }


LABEL = {"congress": "Congress", "insider": "insider-buy", "fund": "fund 13F", "trump": "Trump",
         "news": "news", "own": "your-own-idea", "other": "other"}


def insights(positions: list[dict], by_signal: dict, signal_stats_json: str | None) -> list[str]:
    """Plain-language patterns in your trades. Small samples are flagged as such."""
    out: list[str] = []
    scored = [p for p in positions if p.get("return_pct") is not None]
    if not scored:
        return ["Log a few trades to start seeing patterns. Link each one to the feed item that prompted it."]
    if len(scored) < 5:
        out.append(f"Only {len(scored)} position{'s' if len(scored) != 1 else ''} so far: treat everything below as early hints, not patterns.")

    ranked = sorted(((s, v) for s, v in by_signal.items() if v["positions"] >= 2), key=lambda x: x[1]["avg_return_pct"], reverse=True)
    if len(ranked) >= 2:
        (bs, b), (ws, w) = ranked[0], ranked[-1]
        out.append(f"Your {LABEL[bs]} trades are doing best: avg {b['avg_return_pct']:+.1f}% over {b['positions']} positions, "
                   f"vs {w['avg_return_pct']:+.1f}% for {LABEL[ws]} trades.")
    vs = [p["vs_spy_pct"] for p in scored if p.get("vs_spy_pct") is not None]
    if vs:
        beat = sum(1 for v in vs if v > 0)
        out.append(f"{beat} of {len(vs)} positions beat simply holding the S&P 500 over the same dates "
                   f"(average {statistics.mean(vs):+.1f} points).")

    winners = [p for p in scored if p["status"] == "closed" and p["return_pct"] > 0]
    losers = [p for p in scored if p["status"] == "closed" and p["return_pct"] <= 0]
    if len(winners) >= 2 and len(losers) >= 2:
        dw, dl = statistics.mean(p["days"] for p in winners), statistics.mean(p["days"] for p in losers)
        if dl > dw * 1.5:
            out.append(f"You hold losing trades much longer than winners ({dl:.0f} vs {dw:.0f} days). "
                       "Cutting losers sooner, or setting a stop before you buy, is the usual fix.")
        elif dw > dl * 1.5:
            out.append(f"You let winners run ({dw:.0f} days) and cut losers fairly quickly ({dl:.0f} days). That's a good habit.")
        avg_w = statistics.mean(p["return_pct"] for p in winners)
        avg_l = statistics.mean(p["return_pct"] for p in losers)
        out.append(f"Average win {avg_w:+.1f}%, average loss {avg_l:+.1f}%.")

    lagged = [p for p in scored if p.get("days_after_signal") is not None]
    quick = [p["return_pct"] for p in lagged if p["days_after_signal"] <= 3]
    slow = [p["return_pct"] for p in lagged if p["days_after_signal"] > 3]
    if len(quick) >= 2 and len(slow) >= 2:
        out.append(f"Acting within 3 days of a signal: avg {statistics.mean(quick):+.1f}%. "
                   f"Waiting longer: avg {statistics.mean(slow):+.1f}%.")

    for p in scored:
        if p["status"] == "open" and p["return_pct"] <= -15:
            out.append(f"Open {p['ticker']} position is down {p['return_pct']:.0f}% after {p['days']} days. "
                       "Worth checking whether the reason you bought it still holds.")

    if signal_stats_json:
        import json
        s = json.loads(signal_stats_json)
        best = sorted(((k, v) for k, v in s.get("by_source", {}).items() if v.get("n90", 0) >= 10 and v.get("avg_excess_90") is not None),
                      key=lambda x: x[1]["avg_excess_90"], reverse=True)
        if best:
            k, v = best[0]
            out.append(f"Across all tracked signals, {LABEL.get(k, k)} buys have done best 90 days after disclosure: "
                       f"{v['avg_excess_90']:+.1f} points vs the S&P 500 (n={v['n90']}). Past results don't guarantee future ones.")
    return out
