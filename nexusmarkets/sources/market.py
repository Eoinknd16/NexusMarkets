"""Prices and headlines. Yahoo Finance's public chart and RSS endpoints (no key);
Finnhub company news too if FINNHUB_API_KEY is set."""
from __future__ import annotations

import datetime as dt
import logging
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

from .. import net
from ..config import settings

log = logging.getLogger(__name__)


def yahoo_symbol(sym: str) -> str:
    return sym.upper().replace(".", "-")


def parse_chart(payload: dict) -> dict | None:
    res = (payload.get("chart", {}).get("result") or [None])[0]
    if not res:
        return None
    ts = res.get("timestamp") or []
    closes = ((res.get("indicators", {}).get("quote") or [{}])[0].get("close")) or []
    series = [(dt.datetime.fromtimestamp(t, dt.timezone.utc).date().isoformat(), c) for t, c in zip(ts, closes) if c is not None]
    meta = res.get("meta", {})
    return {
        "price": meta.get("regularMarketPrice") or (series[-1][1] if series else None),
        "prev_close": meta.get("chartPreviousClose") or meta.get("previousClose"),
        "currency": meta.get("currency"),
        "name": meta.get("longName") or meta.get("shortName"),
        "series": series,
    }


def close_on(series: list[tuple[str, float]], day: str | None) -> float | None:
    """Closing price on `day`, or the next trading day after it."""
    if not day or not series:
        return None
    for d, c in series:
        if d >= day:
            return c
    return None


async def chart(db, sym: str, rng: str = "2y", max_age: float = 30 * 60) -> dict | None:
    key = f"chart:{sym}:{rng}"
    hit = db.cache_get(key, max_age)
    if hit is not None and (hit or db.cache_get(key + ":fail", 120) is not None):
        return hit or None
    data = None
    for host in ("query1", "query2"):
        try:
            r = await net.get(f"https://{host}.finance.yahoo.com/v8/finance/chart/{yahoo_symbol(sym)}",
                              params={"range": rng, "interval": "1d"})
            data = parse_chart(r.json())
            if data and data["series"]:
                break
        except Exception as e:
            log.info("yahoo chart %s (%s): %s", sym, host, e)
    if not data or not data["series"]:
        # Yahoo sometimes refuses cloud servers; Stooq's free daily CSV is the fallback.
        try:
            data = await stooq_chart(sym, rng)
        except Exception as e:
            log.info("stooq chart %s: %s", sym, e)
            data = None
    if not data and settings.finnhub_key:
        # Last resort: Finnhub's live quote (no history on the free plan, but at least a price).
        try:
            q = (await net.get("https://finnhub.io/api/v1/quote", params={"symbol": sym.upper(), "token": settings.finnhub_key})).json()
            if q.get("c"):
                today = dt.date.today().isoformat()
                yday = (dt.date.today() - dt.timedelta(days=1)).isoformat()
                data = {"price": q["c"], "prev_close": q.get("pc"), "currency": "USD", "name": None,
                        "series": [(yday, q.get("pc") or q["c"]), (today, q["c"])], "quote_only": True}
        except Exception as e:
            log.info("finnhub quote %s: %s", sym, e)
    if not data:
        log.warning("no price for %s from Yahoo, Stooq or Finnhub", sym)
    # Failures are only remembered for 2 minutes so a blip doesn't blank prices for half an hour.
    db.cache_put(key, data or {})
    if not data:
        db.cache_put(key + ":fail", 1)
    return data


def parse_stooq(csv_text: str, rng: str = "2y") -> dict | None:
    rows = [ln.split(",") for ln in csv_text.strip().splitlines()[1:]]
    series = []
    for r in rows:
        try:
            series.append((r[0], float(r[4])))
        except (IndexError, ValueError):
            continue
    if not series:
        return None
    years = {"1y": 1, "2y": 2, "5y": 5}.get(rng, 2)
    cutoff = (dt.date.today() - dt.timedelta(days=366 * years)).isoformat()
    series = [p for p in series if p[0] >= cutoff]
    return {"price": series[-1][1], "prev_close": series[-2][1] if len(series) > 1 else None,
            "currency": None, "name": None, "series": series}


async def stooq_chart(sym: str, rng: str = "2y") -> dict | None:
    s = sym.lower().replace(".", "-")
    if "." not in s and not s.endswith(".us"):
        s += ".us"
    r = await net.get("https://stooq.com/q/d/l/", params={"s": s, "i": "d"})
    return parse_stooq(r.text, rng)


def parse_rss(xml_text: str, limit: int = 8) -> list[dict]:
    root = ET.fromstring(xml_text)
    out = []
    for item in root.iter("item"):
        when = item.findtext("pubDate")
        try:
            when = parsedate_to_datetime(when).isoformat() if when else None
        except (TypeError, ValueError):
            pass
        out.append({"title": (item.findtext("title") or "").strip(), "url": item.findtext("link"),
                    "published": when, "source": "Yahoo Finance"})
        if len(out) >= limit:
            break
    return out


async def news(db, sym: str) -> list[dict]:
    key = f"news:{sym}"
    hit = db.cache_get(key, 20 * 60)
    if hit is not None:
        return hit
    items: list[dict] = []
    try:
        r = await net.get("https://feeds.finance.yahoo.com/rss/2.0/headline",
                          params={"s": yahoo_symbol(sym), "region": "US", "lang": "en-US"})
        items = parse_rss(r.text)
    except Exception as e:
        log.debug("rss %s: %s", sym, e)
    if settings.finnhub_key and len(items) < 5:
        try:
            today = dt.date.today()
            r = await net.get("https://finnhub.io/api/v1/company-news", params={
                "symbol": sym.upper(), "from": (today - dt.timedelta(days=10)).isoformat(),
                "to": today.isoformat(), "token": settings.finnhub_key})
            for n in r.json()[:8]:
                items.append({"title": n.get("headline"), "url": n.get("url"), "source": n.get("source"),
                              "published": dt.datetime.fromtimestamp(n.get("datetime", 0), dt.timezone.utc).isoformat()})
        except Exception as e:
            log.debug("finnhub %s: %s", sym, e)
    db.cache_put(key, items)
    return items


async def performance_since(db, sym: str | None, day: str | None) -> dict | None:
    """% move from the close on `day` to now."""
    if not sym or not day:
        return None
    c = await chart(db, sym)
    if not c:
        return None
    start = close_on(c["series"], day)
    now = c["price"]
    if not start or not now:
        return None
    return {"from_price": round(start, 4), "price": round(now, 4), "change_pct": round((now / start - 1) * 100, 2),
            "currency": c.get("currency")}
