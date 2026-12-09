"""Extra signals with research behind them, used in every Nexus review:

- Earnings drift: after a clear beat (or miss) of analysts' estimates, prices tend to keep drifting the
  same way for weeks ("post-earnings-announcement drift").
- Analyst trend: analysts turning more positive (or negative) over the last couple of months.
- Opportunistic insiders: insiders who don't usually buy at this time of year. Routine buyers (same month
  every year: bonuses, plans) carry little information; the rest have historically beaten the market.

Finnhub's free plan has the first two. Results are cached for a day so the nightly scan and the app share them.
"""
from __future__ import annotations

import datetime as dt
import logging

from . import net
from .config import settings
from .scoring import Score

log = logging.getLogger(__name__)


async def _finnhub(db, path: str, sym: str):
    key = f"fh:{path}:{sym}"
    hit = db.cache_get(key, 86400)
    if hit is not None:
        return hit or None
    data = None
    if settings.finnhub_key:
        try:
            data = (await net.get(f"https://finnhub.io/api/v1{path}", params={"symbol": sym, "token": settings.finnhub_key})).json()
        except Exception as e:
            log.info("finnhub %s %s: %s", path, sym, e)
    db.cache_put(key, data if data else {})
    return data or None


def earnings_points(s: Score, rows: list[dict] | None, today: dt.date | None = None) -> None:
    """rows: Finnhub /stock/earnings (newest first): period, actual, estimate, surprisePercent."""
    if not rows:
        return
    today = today or dt.date.today()
    last = rows[0]
    try:
        period = dt.date.fromisoformat(last.get("period"))
    except (TypeError, ValueError):
        return
    # Results come out ~3-6 weeks after the quarter ends; drift lasts ~60 trading days after that.
    if (today - period).days > 140:
        return
    sp = last.get("surprisePercent")
    if sp is None:
        a, e = last.get("actual"), last.get("estimate")
        if a is None or not e:
            return
        sp = (a - e) / abs(e) * 100
    beats = sum(1 for r in rows[:4] if (r.get("surprisePercent") or 0) > 0)
    if sp >= 10:
        s.add(10, f"Beat earnings estimates by {sp:.0f}% last quarter: beats like this tend to keep drifting up", "earnings_beat")
    elif sp >= 3:
        s.add(6, f"Beat earnings estimates by {sp:.0f}% last quarter", "earnings_beat")
    elif sp <= -10:
        s.add(-8, f"Missed earnings estimates by {abs(sp):.0f}% last quarter: misses tend to keep drifting down")
    elif sp <= -3:
        s.add(-4, f"Missed earnings estimates by {abs(sp):.0f}% last quarter")
    if beats == 4 and sp >= 3:
        s.add(3, "Beat estimates 4 quarters in a row", "earnings_beat")


def _net(r: dict) -> float | None:
    n = sum((r.get(k) or 0) for k in ("strongBuy", "buy", "hold", "sell", "strongSell"))
    if not n:
        return None
    return (2 * (r.get("strongBuy") or 0) + (r.get("buy") or 0) - (r.get("sell") or 0) - 2 * (r.get("strongSell") or 0)) / n


def analyst_points(s: Score, rows: list[dict] | None) -> None:
    """rows: Finnhub /stock/recommendation (newest month first)."""
    if not rows or len(rows) < 3:
        return
    now, before = _net(rows[0]), _net(rows[2])
    if now is None or before is None:
        return
    d = now - before
    if d >= 0.25:
        s.add(6, "Analysts turned clearly more positive over the last 2 months", "analyst_up")
    elif d >= 0.12:
        s.add(3, "Analysts a bit more positive than 2 months ago", "analyst_up")
    elif d <= -0.25:
        s.add(-6, "Analysts turned clearly more negative over the last 2 months")
    elif d <= -0.12:
        s.add(-3, "Analysts a bit more negative than 2 months ago")


def is_routine(buy_dates: list[str], on: str) -> bool:
    """Bought in the same calendar month in at least 2 of the 3 previous years: a routine buyer."""
    try:
        d = dt.date.fromisoformat(on)
    except ValueError:
        return False
    years = {int(x[:4]) for x in buy_dates if x[5:7] == f"{d.month:02d}" and x[:4].isdigit() and int(x[:4]) < d.year}
    return len(years & {d.year - 1, d.year - 2, d.year - 3}) >= 2


def insider_kind_points(s: Score, buys: list[tuple[str, dict | None, str]]) -> None:
    """buys: (name, track_record, trade date) for the insiders buying now."""
    opp = [n for n, tr, on in buys if tr is not None and not is_routine(tr.get("buy_dates") or [], on)]
    rout = [n for n, tr, on in buys if tr is not None and is_routine(tr.get("buy_dates") or [], on)]
    if opp:
        s.add(6, f"{opp[0]} doesn't usually buy at this time of year: an opportunistic buy (historically the useful kind)",
              "insider_opportunistic")
    elif rout:
        s.add(-4, f"{rout[0]} buys around this month most years: a routine buy, which says less")


async def points(db, s: Score, sym: str) -> None:
    if "." in sym:  # not a US listing: nothing from Finnhub's free plan
        return
    earnings_points(s, await _finnhub(db, "/stock/earnings", sym))
    analyst_points(s, await _finnhub(db, "/stock/recommendation", sym))
