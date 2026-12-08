"""Prices and headlines. Yahoo Finance's public chart and RSS endpoints (no key);
Finnhub company news too if FINNHUB_API_KEY is set."""
from __future__ import annotations

import datetime as dt
import logging
import time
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


_yahoo_blocked_until = 0.0
_crumb: str | None = None


async def _yahoo_crumb() -> str | None:
    """Yahoo wants the cookie + 'crumb' a browser gets; servers without one get 401/429 much sooner."""
    global _crumb
    if _crumb:
        return _crumb
    c = net.client()
    try:
        await c.get("https://fc.yahoo.com", headers={"User-Agent": net.BROWSER_UA}, timeout=10.0)
        r = await c.get("https://query1.finance.yahoo.com/v1/test/getcrumb", headers={"User-Agent": net.BROWSER_UA}, timeout=10.0)
        if r.status_code == 200 and r.text and "<" not in r.text and len(r.text) < 40:
            _crumb = r.text.strip()
    except Exception as e:
        log.info("yahoo crumb: %r", e)
    return _crumb


async def _yahoo_history(sym: str) -> dict | None:
    global _yahoo_blocked_until, _crumb
    if time.time() < _yahoo_blocked_until:
        return None
    params = {"range": "5y", "interval": "1d"}
    crumb = await _yahoo_crumb()
    if crumb:
        params["crumb"] = crumb
    try:
        r = await net.get(f"https://query2.finance.yahoo.com/v8/finance/chart/{yahoo_symbol(sym)}", params=params)
        return parse_chart(r.json())
    except net.HttpError as e:
        if e.status == 429:
            _yahoo_blocked_until = time.time() + 15 * 60  # back off; Finnhub covers live prices meanwhile
            log.warning("yahoo rate limit: pausing price history for 15 minutes")
        elif e.status in (401, 403):
            _crumb = None
        log.info("yahoo chart %s: %s", sym, e)
    except Exception as e:
        log.info("yahoo chart %s: %r", sym, e)
    return None


async def _history(db, sym: str) -> dict | None:
    """Up to 5 years of daily closes. Kept for 12 hours (history doesn't change), failures for 15 minutes."""
    key = f"hist:{sym}"
    hit = db.cache_get(key, 12 * 3600)
    if hit:
        return hit
    if hit is not None and db.cache_get(key + ":fail", 15 * 60) is not None:
        return None
    data = None
    for name, fn in (("tiingo", _tiingo_history), ("yahoo", _yahoo_history), ("nasdaq", _nasdaq_history), ("stooq", _stooq_history)):
        if name == "tiingo" and not settings.tiingo_key:
            continue
        try:
            data = await fn(sym)
        except Exception as e:
            log.info("%s history %s: %r", name, sym, e)
            data = None
        if data and len(data.get("series") or []) >= 10:
            data["source"] = name
            break
        data = None
    db.cache_put(key, data or {})
    if not data:
        db.cache_put(key + ":fail", 1)
    return data


async def _live(db, sym: str) -> dict | None:
    """Live quote from Finnhub (60 calls/minute on the free plan), kept for 2 minutes."""
    if not settings.finnhub_key:
        return None
    key = f"live:{sym}"
    hit = db.cache_get(key, 120)
    if hit is not None:
        return hit or None
    q = None
    try:
        r = (await net.get("https://finnhub.io/api/v1/quote", params={"symbol": sym.upper(), "token": settings.finnhub_key})).json()
        if r.get("c"):
            q = {"price": r["c"], "prev_close": r.get("pc"), "at": r.get("t")}
    except Exception as e:
        log.info("finnhub quote %s: %s", sym, e)
    db.cache_put(key, q or {})
    return q


async def chart(db, sym: str, rng: str = "2y", max_age: float = 0, live: bool = True) -> dict | None:
    """Daily closes for the range plus an up-to-date price. History from Yahoo (or Stooq),
    live price from Finnhub when there's a key. [max_age] is kept for older callers."""
    sym = sym.upper()
    hist = await _history(db, sym)
    live = await _live(db, sym) if (live or not hist) else None
    if not hist and not live:
        log.warning("no price for %s (Yahoo/Stooq history and Finnhub quote all failed)", sym)
        return None
    series = [tuple(p) for p in (hist or {}).get("series", [])]
    today = dt.date.today().isoformat()
    if live:
        price, prev = live["price"], live.get("prev_close")
        if series and series[-1][0] == today:
            series[-1] = (today, price)
        elif series:
            series.append((today, price))
        else:
            yday = (dt.date.today() - dt.timedelta(days=1)).isoformat()
            series = [(yday, prev or price), (today, price)]
    else:
        price = hist.get("price") or (series[-1][1] if series else None)
        prev = series[-2][1] if len(series) >= 2 else hist.get("prev_close")
    years = {"1y": 1, "2y": 2, "5y": 5}.get(rng, 2)
    cutoff = (dt.date.today() - dt.timedelta(days=366 * years)).isoformat()
    trimmed = [p for p in series if p[0] >= cutoff] or series
    return {"price": price, "prev_close": prev, "currency": (hist or {}).get("currency") or "USD",
            "name": (hist or {}).get("name"), "series": trimmed, "quote_only": not hist}


async def _stooq_history(sym: str) -> dict | None:
    return await stooq_chart(sym, "5y")


def parse_nasdaq(payload: dict) -> dict | None:
    rows = (((payload or {}).get("data") or {}).get("tradesTable") or {}).get("rows") or []
    series = []
    for r in rows:
        try:
            m, d, y = r["date"].split("/")
            series.append((f"{y}-{m}-{d}", float(r["close"].replace("$", "").replace(",", ""))))
        except (KeyError, ValueError, AttributeError):
            continue
    series.sort()
    if not series:
        return None
    return {"price": series[-1][1], "prev_close": series[-2][1] if len(series) > 1 else None,
            "currency": "USD", "name": None, "series": series}


async def _nasdaq_history(sym: str) -> dict | None:
    """Nasdaq.com's public data (no key). It wants browser-like headers."""
    today = dt.date.today()
    r = await net.get(f"https://api.nasdaq.com/api/quote/{sym.upper()}/historical", headers={
        "Accept": "application/json, text/plain, */*", "Origin": "https://www.nasdaq.com", "Referer": "https://www.nasdaq.com/",
    }, params={"assetclass": "stocks", "fromdate": (today - dt.timedelta(days=5 * 366)).isoformat(),
               "todate": today.isoformat(), "limit": 9999})
    data = parse_nasdaq(r.json())
    if not data:  # ETFs live under a different asset class
        r = await net.get(f"https://api.nasdaq.com/api/quote/{sym.upper()}/historical", headers={
            "Accept": "application/json, text/plain, */*", "Origin": "https://www.nasdaq.com", "Referer": "https://www.nasdaq.com/",
        }, params={"assetclass": "etf", "fromdate": (today - dt.timedelta(days=5 * 366)).isoformat(),
                   "todate": today.isoformat(), "limit": 9999})
        data = parse_nasdaq(r.json())
    return data


def parse_tiingo(rows: list) -> dict | None:
    series = [(r["date"][:10], float(r.get("adjClose") or r["close"])) for r in rows or [] if r.get("date") and (r.get("adjClose") or r.get("close"))]
    if not series:
        return None
    return {"price": series[-1][1], "prev_close": series[-2][1] if len(series) > 1 else None,
            "currency": "USD", "name": None, "series": series}


async def _tiingo_history(sym: str) -> dict | None:
    """Tiingo end-of-day prices (free key, 1,000 requests a day): made for this, works from servers."""
    start = (dt.date.today() - dt.timedelta(days=5 * 366)).isoformat()
    r = await net.get(f"https://api.tiingo.com/tiingo/daily/{sym.lower().replace('.', '-')}/prices",
                      params={"startDate": start, "token": settings.tiingo_key})
    return parse_tiingo(r.json())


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
    c = await chart(db, sym, live=False)  # feed rows: last close is plenty, saves Finnhub calls
    if not c:
        return None
    start = close_on(c["series"], day)
    now = c["price"]
    if not start or not now:
        return None
    return {"from_price": round(start, 4), "price": round(now, 4), "change_pct": round((now / start - 1) * 100, 2),
            "currency": c.get("currency")}
