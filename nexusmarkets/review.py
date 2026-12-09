"""'Nexus review' for any stock you look up: one score with every point explained, using the same
rules as the feed plus the company's health, trend, valuation and upcoming results.

Starts from a neutral 40. Not a recommendation.
"""
from __future__ import annotations

import datetime as dt

from . import company, enrich, extras, names, scorecard, screen
from .scoring import Score, health_points, is_exec, track_points
from .config import settings


def verdict(score: int) -> str:
    if score >= 70:
        return "Strong case for a closer look"
    if score >= 55:
        return "Some real positives"
    if score >= 40:
        return "Neutral: nothing special either way"
    return "Caution: more red flags than reasons"


def current_style(db) -> str:
    st = db.get_kv("picks_style") or "swing"
    return st if st in screen.STYLES else "swing"


REVIEW_MAX_AGE = 20 * 3600  # a review from the picks run (or an earlier visit) is reused for this long


def cached(db, sym: str, style: str | None = None) -> dict | None:
    style = style if style in screen.STYLES else current_style(db)
    return db.cache_get(f"review:{style}:{sym.upper().strip()}", REVIEW_MAX_AGE)


async def review(db, sym: str, style: str | None = None) -> dict:
    sym = sym.upper().strip()
    style = style if style in screen.STYLES else current_style(db)
    rv = await _review(db, sym, style)
    rv["scored_at"] = dt.datetime.now().timestamp()
    db.cache_put(f"review:{style}:{sym}", rv)
    return rv


async def _review(db, sym: str, style: str) -> dict:
    c = await company.company(db, sym)
    h = await company.health(db, sym)
    since = (dt.date.today() - dt.timedelta(days=90)).isoformat()
    ev = db.query("SELECT * FROM events WHERE ticker=? AND COALESCE(disclosed_on, traded_on, '') >= ? ORDER BY disclosed_on DESC", (sym, since))
    s = Score()
    s.add(40, "Starting point (neutral)")

    ins = [e for e in ev if e["source"] == "insider" and e["side"] == "buy"]
    buyers = {e["actor"] for e in ins}
    if len(buyers) >= 3:
        s.add(28, f"{len(buyers)} different insiders bought in the last 90 days", "insider_cluster")
    elif len(buyers) == 2:
        s.add(18, "2 different insiders bought in the last 90 days", "insider_cluster")
    elif buyers:
        s.add(10, f"An insider bought ({next(iter(buyers))})", "insider")
    if any(is_exec((e["detail"] or {}).get("role", "")) for e in ins):
        s.add(8, "A top executive was among the buyers", "insider_exec")
    if any((e.get("amount_high") or 0) >= 1_000_000 for e in ins):
        s.add(5, "At least one insider buy over $1M", "insider")
    # Track record of the insiders buying now (best effort: fetched if missing).
    for e in ins[:2]:
        d = e["detail"] or {}
        if "track_record" not in d and d.get("owner_cik") and settings.sec_ready:
            try:
                d["track_record"] = await enrich.insider_track_record(db, d["owner_cik"], e.get("traded_on") or since)
                db.set_detail(e["id"], d)
            except Exception:
                d["track_record"] = None
        track_points(s, d.get("track_record"), e["actor"])
    extras.insider_kind_points(s, [(e["actor"], (e["detail"] or {}).get("track_record"), e.get("traded_on") or since) for e in ins[:2]])

    cong_buys = [e for e in ev if e["source"] == "congress" and e["side"] == "buy"]
    cong_sells = [e for e in ev if e["source"] == "congress" and e["side"] == "sell"]
    watched = [e for e in cong_buys if any(w.lower() in e["actor"].lower() for w in settings.watch_members)]
    if watched:
        s.add(12, f"Bought by {watched[0]['actor']} (on your watch list)", "congress")
    others = len(cong_buys) - len(watched)
    if others:
        s.add(min(8, 4 * others), f"{others} other Congress purchase{'s' if others > 1 else ''}", "congress")
    if len(cong_sells) >= 3:
        s.add(-5, f"{len(cong_sells)} Congress sales")
    for e in ev:
        if e["source"] == "fund" and e["side"] in ("new", "add"):
            s.add(8, f"{e['actor']} {'opened' if e['side'] == 'new' else 'added to'} a position", "fund")
            break
    for e in ev:
        if e["source"] == "fund" and e["side"] == "exit":
            s.add(-6, f"{e['actor']} sold out")
            break
    if any(e["source"] == "trump" and e["side"] == "buy" for e in ev):
        s.add(4, "In a recent Trump purchase report", "trump")

    st = c.get("price_stats") or {}
    m = await screen.metrics(db, sym) if settings.finnhub_key else None
    if m:
        # Same rules as the market-wide screen for the chosen style (swing / growth / long-term quality).
        before = s.total
        screen.style_points(s, m, style, (c.get("quote") or {}).get("price"))
        if s.total - before >= 10:
            s.tags.append(f"screen_{style}")
        health_points(s, {k: v for k, v in h.items() if k not in ("net_income_ttm", "revenue_growth_yoy_pct")})
    else:
        health_points(s, h)
        m3 = st.get("change_3m_pct") or h.get("change_3m_pct")
        if m3 is not None and m3 >= 20:
            s.add(4, f"Strong 3-month trend ({m3:+.0f}%)")
        elif m3 is not None and m3 <= -25:
            s.add(-6, f"Falling hard ({m3:+.0f}% in 3 months)")
        pe = c.get("pe_ratio")
        ni = (c.get("fundamentals") or {}).get("net_income_ttm")
        if pe is not None and pe > 80:
            s.add(-4, f"Expensive: P/E of {pe:.0f}")
        elif pe is not None and pe < 15 and (ni or 0) > 0:
            s.add(3, f"Cheap on earnings: P/E of {pe:.0f}")
    await extras.points(db, s, sym)
    scorecard.apply_tuning(db, s)
    vol = st.get("volatility_pct")
    if vol is not None and vol >= 80:
        s.add(-4, f"Extremely volatile (~{vol:.0f}% a year)")
    e = c.get("earnings") or {}
    if e.get("date"):
        days = (dt.date.fromisoformat(e["date"]) - dt.date.today()).days
        if 0 <= days <= 7:
            s.add(-5, f"Results due in {days} days: the price can jump either way")
    for f in c.get("filings", []):
        if f["level"] == "warn" and (dt.date.today() - dt.date.fromisoformat(f["filed"])).days <= 90:
            s.add(-10, f"Serious filing: {f['what']} ({f['filed']})")
            break

    score = max(0, min(100, s.total))
    return {
        "symbol": sym, "name": c.get("name"), "score": score, "verdict": verdict(score), "style": style,
        "style_label": screen.STYLE_LABELS[style],
        "breakdown": s.why,
        "tags": s.tags,
        "t212": c.get("t212"),
        "signals_90d": len(ev),
        "note": "Starts at a neutral 40; each line shows the points it added or took away. A research aid, not advice.",
    }


def search(q: str, limit: int = 10) -> list[dict]:
    q = q.strip().upper()
    if not q:
        return []
    idx = names.index
    exact, prefix, by_name = [], [], []
    for sym in idx.symbols:
        title = idx.title.get(sym, "")
        if sym == q:
            exact.append(sym)
        elif sym.startswith(q):
            prefix.append(sym)
        elif len(q) >= 3 and q in title.upper():
            by_name.append(sym)
    out = exact + sorted(prefix, key=len) + sorted(by_name, key=len)
    return [{"symbol": s, "name": idx.title.get(s)} for s in out[:limit]]
