"""How the signals themselves have done: for every buy-type event, the stock's move 30 and 90 days
after it was disclosed (the earliest you could have acted), compared with the S&P 500.

This is what tells you whether a source is worth following at all, separate from your own trades.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import statistics
from collections import defaultdict

from .sources import market

log = logging.getLogger(__name__)
BENCH = "SPY"


def _ret(series, start: str, days: int | None, now_price=None) -> float | None:
    a = market.close_on(series, start)
    if not a:
        return None
    if days is None:
        b = now_price
    else:
        end = (dt.date.fromisoformat(start) + dt.timedelta(days=days)).isoformat()
        if end > dt.date.today().isoformat():
            return None
        b = market.close_on(series, end)
    return (b / a - 1) * 100 if b else None


def summarize(rows: list[dict]) -> dict:
    def agg(rs: list[dict]) -> dict:
        out = {"n": len(rs)}
        for k in ("30", "90"):
            ex = [r[f"excess_{k}"] for r in rs if r.get(f"excess_{k}") is not None]
            raw = [r[f"ret_{k}"] for r in rs if r.get(f"ret_{k}") is not None]
            out[f"n{k}"] = len(ex)
            out[f"avg_ret_{k}"] = round(statistics.mean(raw), 2) if raw else None
            out[f"avg_excess_{k}"] = round(statistics.mean(ex), 2) if ex else None
            out[f"beat_spy_pct_{k}"] = round(100 * sum(1 for x in ex if x > 0) / len(ex), 1) if ex else None
        return out

    by_source, by_band, by_actor = defaultdict(list), defaultdict(list), defaultdict(list)
    for r in rows:
        by_source[r["source"]].append(r)
        band = "70+" if r["score"] >= 70 else "40-69" if r["score"] >= 40 else "under 40"
        by_band[band].append(r)
        if r["source"] in ("congress", "fund"):
            by_actor[r["actor"]].append(r)
    actors = {a: agg(rs) for a, rs in by_actor.items() if len(rs) >= 3}
    top_actors = sorted(((a, s) for a, s in actors.items() if s["avg_excess_90"] is not None),
                        key=lambda x: x[1]["avg_excess_90"], reverse=True)
    return {
        "updated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
        "by_source": {k: agg(v) for k, v in by_source.items()},
        "by_score": {k: agg(v) for k, v in by_band.items()},
        "top_actors": [{"actor": a, **s} for a, s in top_actors[:10]],
        "bottom_actors": [{"actor": a, **s} for a, s in top_actors[-5:][::-1]] if len(top_actors) > 10 else [],
        "note": "Measured from the disclosure date, i.e. the first day you could have known. Excess = stock move minus the S&P 500's.",
    }


async def run(db, max_tickers: int = 250) -> dict:
    since = (dt.date.today() - dt.timedelta(days=400)).isoformat()
    events = db.query(
        "SELECT id, source, actor, ticker, score, COALESCE(disclosed_on, traded_on) AS d FROM events "
        "WHERE ticker IS NOT NULL AND side IN ('buy','new','add') AND COALESCE(disclosed_on, traded_on) >= ? "
        "ORDER BY d DESC", (since,))
    bench = await market.chart(db, BENCH, "2y", max_age=12 * 3600, live=False)
    if not bench:
        return {}
    tickers = []
    for e in events:
        if e["ticker"] not in tickers:
            tickers.append(e["ticker"])
    tickers = set(tickers[:max_tickers])
    rows = []
    for e in events:
        if e["ticker"] not in tickers:
            continue
        c = await market.chart(db, e["ticker"], "2y", max_age=12 * 3600, live=False)
        if not c:
            continue
        r = {"source": e["source"], "actor": e["actor"], "score": e["score"]}
        for days, k in ((30, "30"), (90, "90")):
            s, b = _ret(c["series"], e["d"], days), _ret(bench["series"], e["d"], days)
            r[f"ret_{k}"] = s
            r[f"excess_{k}"] = (s - b) if (s is not None and b is not None) else None
        rows.append(r)
    out = summarize(rows)
    db.set_kv("signal_stats_json", json.dumps(out))
    log.info("signals: %d events measured", len(rows))
    return out
