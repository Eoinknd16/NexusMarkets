"""Background enrichment that the score needs but collectors don't fetch:

- An insider's track record: how their earlier open-market buys did 90 days later (from their own
  Form 4 history on EDGAR, priced with split-adjusted history so reverse splits don't fake gains).
- Company health per ticker (losses, collapse from peak, reverse split), cached for a day.

Runs every 30 minutes over recent events, then rescores.
"""
from __future__ import annotations

import datetime as dt
import logging
import statistics

from . import company, net, scoring
from .config import settings
from .sources import insiders, market

log = logging.getLogger(__name__)


def track_from_buys(buys: list[dict], series_by_sym: dict[str, list], bench: list | None, exclude_after: str) -> dict | None:
    """buys: [{symbol, date}]. Only buys at least 90 days old (before exclude_after) are scored."""
    rows = []
    cutoff = (dt.date.fromisoformat(exclude_after) - dt.timedelta(days=90)).isoformat()
    for b in buys:
        if b["date"] > cutoff:
            continue
        s = series_by_sym.get(b["symbol"])
        if not s:
            continue
        a = market.close_on(s, b["date"])
        end = (dt.date.fromisoformat(b["date"]) + dt.timedelta(days=90)).isoformat()
        z = market.close_on(s, end)
        if not a or not z:
            continue
        r = (z / a - 1) * 100
        ex = None
        if bench:
            ba, bz = market.close_on(bench, b["date"]), market.close_on(bench, end)
            if ba and bz:
                ex = r - (bz / ba - 1) * 100
        rows.append({"symbol": b["symbol"], "date": b["date"], "ret_90d": round(r, 1), "excess_90d": round(ex, 1) if ex is not None else None})
    if not rows:
        return None
    exs = [x["excess_90d"] for x in rows if x["excess_90d"] is not None]
    return {
        "buys": len(rows),
        "avg_90d_pct": round(statistics.mean(x["ret_90d"] for x in rows), 1),
        "avg_excess_90d_pct": round(statistics.mean(exs), 1) if exs else None,
        "winners": sum(1 for x in rows if x["ret_90d"] > 0),
        "recent": rows[-5:],
    }


async def insider_track_record(db, owner_cik: str, before: str) -> dict | None:
    key = f"track2:{owner_cik}:{before[:7]}"
    hit = db.cache_get(key, 7 * 86400)
    if hit is not None:
        return hit or None
    subs = (await net.get(f"https://data.sec.gov/submissions/CIK{owner_cik.zfill(10)}.json")).json()
    r = subs.get("filings", {}).get("recent", {})
    since = (dt.date.fromisoformat(before) - dt.timedelta(days=3 * 365)).isoformat()
    buys: list[dict] = []
    checked = 0
    for i, form in enumerate(r.get("form", [])):
        if form != "4" or not (since <= r["filingDate"][i] < before):
            continue
        if checked >= 25:
            break
        checked += 1
        try:
            xml = await insiders.form4_xml(owner_cik, r["accessionNumber"][i].replace("-", ""))
            f = insiders.parse_form4(xml) if xml else None
        except Exception as e:
            log.debug("track form4: %s", e)
            continue
        if not f or not f["symbol"]:
            continue
        dates = sorted({t["date"] for t in f["transactions"] if t["code"] == "P" and t["date"]})
        if dates:
            buys.append({"symbol": f["symbol"], "date": dates[0]})
    series = {}
    for sym in {b["symbol"] for b in buys}:
        c = await market.chart(db, sym, "5y", live=False)
        if c and c.get("series"):
            series[sym] = c["series"]
    bench = await market.chart(db, "SPY", "5y", live=False)
    out = track_from_buys(sorted(buys, key=lambda b: b["date"]), series, bench["series"] if bench else None, before) or {}
    out["buy_dates"] = sorted({b["date"] for b in buys})  # for spotting routine (same month every year) buyers
    db.cache_put(key, out)
    return out


async def run(db) -> list:
    if not settings.sec_ready:
        return []
    since = (dt.date.today() - dt.timedelta(days=60)).isoformat()
    rows = db.query("SELECT * FROM events WHERE source='insider' AND side='buy' AND COALESCE(disclosed_on, traded_on, '') >= ?", (since,))
    done = 0
    for e in rows:
        d = e["detail"]
        if "track_record" in d or not d.get("owner_cik"):
            continue
        try:
            d["track_record"] = await insider_track_record(db, d["owner_cik"], e.get("traded_on") or e.get("disclosed_on") or dt.date.today().isoformat())
        except Exception as ex:
            log.info("track record %s: %s", e["actor"], ex)
            d["track_record"] = None
        db.set_detail(e["id"], d)
        done += 1
        if done >= 40:  # spread the SEC requests over several runs
            break
    tickers = [r["ticker"] for r in db.query(
        "SELECT ticker, MAX(score) AS s FROM events WHERE ticker IS NOT NULL AND COALESCE(disclosed_on, traded_on, '') >= ? "
        "GROUP BY ticker ORDER BY s DESC LIMIT 80", ((dt.date.today() - dt.timedelta(days=120)).isoformat(),))]
    for t in tickers:
        try:
            await company.health(db, t)
        except Exception as ex:
            log.info("health %s: %s", t, ex)
    scoring.rescore_all(db)
    log.info("enrich: %d track records, %d tickers checked", done, len(tickers))
    return []

