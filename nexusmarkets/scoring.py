"""An 'interest' score (0-100) for each event, built from plain facts so every point can be shown.

Weights follow the research where there is some:
- insider open-market purchases carry the most information, clusters of several insiders
  roughly twice that of a lone buyer, executives more than independent directors;
- the average member of Congress shows no edge after disclosure (leaders are the exception);
- 13F holdings are months old by the time they're public.
And it subtracts for things that often sink a trade: a company losing money, a stock that has
collapsed or reverse-split, an insider whose earlier buys lost money.

This ranks what's worth a look. It is not a prediction and not advice.
"""
from __future__ import annotations

import datetime as dt

from .config import settings

EXEC_WORDS = ("ceo", "chief executive", "cfo", "chief financial", "president", "chair", "coo", "chief operating", "founder")


def _size_points(hi: float | None, steps: list[tuple[float, int]]) -> int:
    for threshold, pts in steps:
        if (hi or 0) >= threshold:
            return pts
    return 0


class Score:
    def __init__(self) -> None:
        self.total = 0
        self.why: list[str] = []
        self.tags: list[str] = []  # which signals fired (for the per-signal scorecard)

    def add(self, pts: int, text: str, tag: str | None = None) -> None:
        if not pts:
            return
        self.total += pts
        self.why.append(f"{'+' if pts > 0 else '−'}{abs(pts)} · {text}")
        if tag and pts > 0 and tag not in self.tags:
            self.tags.append(tag)


def is_exec(role: str) -> bool:
    r = (role or "").lower()
    return any(w in r for w in EXEC_WORDS)


HEALTH_CAP = -20


def health_points(s: Score, h: dict | None) -> None:
    """Company-level penalties shared by feed items and stock reviews. Losses, a collapse, a reverse
    split and a sub-$5 price usually describe the same trouble, so together they take at most 20 points."""
    if not h:
        return
    sub = Score()
    _health_items(sub, h)
    budget = HEALTH_CAP
    for line in sub.why:
        pts = int(line.split(" ·")[0].replace("−", "-").replace("+", ""))
        if pts < 0:
            if budget >= 0:
                continue
            take = max(pts, budget)
            budget -= take
            s.add(take, line.split(" · ", 1)[1] + ("" if take == pts else " (capped)"))
        else:
            s.add(pts, line.split(" · ", 1)[1])


def _health_items(s: Score, h: dict) -> None:
    ni = h.get("net_income_ttm")
    if ni is not None and ni < 0:
        s.add(-8, "Company lost money over the last 12 months")
    peak = h.get("from_peak_5y_pct")
    if peak is not None and peak <= -80:
        s.add(-12, f"Stock is {abs(peak):.0f}% below its 5-year peak")
    elif peak is not None and peak <= -50:
        s.add(-5, f"Stock is {abs(peak):.0f}% below its 5-year peak")
    if h.get("reverse_split_date"):
        s.add(-10, f"Reverse stock split around {h['reverse_split_date']} (often a sign of trouble)")
    p = h.get("price")
    if p is not None and p < 5:
        s.add(-5, "Under $5 a share: big swings and wide spreads")
    g = h.get("revenue_growth_yoy_pct")
    if g is not None and g >= 25:
        s.add(4, f"Revenue up {g:.0f}% on a year ago")


def track_points(s: Score, tr: dict | None, name: str) -> None:
    if not tr or tr.get("buys", 0) < 2:
        return
    ex = tr.get("avg_excess_90d_pct")
    avg = tr.get("avg_90d_pct")
    val = ex if ex is not None else avg
    label = f"{name}'s last {tr['buys']} buys averaged {avg:+.0f}% after 90 days" + (f" ({ex:+.0f} vs S&P 500)" if ex is not None else "")
    if val <= -10:
        s.add(-15, label)
    elif val < 0:
        s.add(-6, label)
    elif val >= 10:
        s.add(12, label)
    elif val > 0:
        s.add(5, label)


def score(e: dict, converging: dict[str, set[str]], cluster: dict[str, dict], health: dict[str, dict] | None = None) -> tuple[int, list[str]]:
    src, side, t = e["source"], e["side"], e.get("ticker")
    d = e.get("detail") or {}
    s = Score()

    if src == "congress":
        s.add(18, "Congress trade")
        s.add(_size_points(e.get("amount_high") or e.get("amount_low"), [(1_000_000, 18), (250_000, 10), (50_000, 5)]),
              f"Large trade ({d.get('amount_range')})")
        if side == "buy":
            s.add(8, "A purchase (buys tell you more than sells)")
        if any(w.lower() in (e.get("actor") or "").lower() for w in settings.watch_members):
            s.add(20, "On your watch list (leaders' trades have the best record)")
        if d.get("is_option"):
            s.add(8, "Options trade (a more deliberate bet)")
        lag = d.get("days_to_disclose")
        if lag is not None and lag <= 10:
            s.add(6, f"Disclosed quickly ({lag} days after the trade)")
        elif lag is not None and lag > 45:
            s.add(-5, f"Disclosed late ({lag} days): the move may be over")
    elif src == "insider":
        s.add(30, "Insider bought with their own money")
        s.add(_size_points(e.get("amount_high"), [(1_000_000, 15), (250_000, 10), (100_000, 4)]), f"${(e.get('amount_high') or 0):,.0f} purchase")
        role = d.get("role") or ""
        if is_exec(role):
            s.add(18, f"Top executive ({role})")
        elif d.get("independent_director") or role.strip() == "Director":
            s.add(2, "Independent director (less inside knowledge than executives)")
        elif role:
            s.add(6, f"Officer ({role})")
        inc = d.get("stake_increase_pct")
        if inc and inc >= 20:
            s.add(6, f"Grew their own stake by {inc:.0f}%")
        c = cluster.get(t or "", {})
        if c.get("n", 0) >= 3:
            s.add(28, f"{c['n']} different insiders bought {t} in the last 30 days")
        elif c.get("n", 0) == 2:
            s.add(18, f"2 different insiders bought {t} in the last 30 days")
        if c.get("n", 0) >= 2 and c.get("execs", 0) >= 1:
            s.add(5, "An executive is part of the buying")
        track_points(s, d.get("track_record"), e.get("actor") or "This insider")
    elif src == "fund":
        s.add(20, "Big-fund 13F filing (holdings are weeks to months old)")
        if side == "new":
            s.add(15, "Brand-new position")
        elif side == "add":
            s.add(7, "Added to an existing position")
        elif side == "exit":
            s.add(5, "Sold out completely")
        w = d.get("portfolio_weight_pct") or 0
        if w >= 5:
            s.add(15, f"{w:.1f}% of the whole fund")
        elif w >= 2:
            s.add(7, f"{w:.1f}% of the fund")
    elif src == "trump":
        if side == "filing":
            s.add(45, "New Trump disclosure")
        else:
            s.add(30, "From a Trump transaction report (read from a scan: check the PDF)")
            s.add(_size_points(e.get("amount_high"), [(1_000_000, 12), (250_000, 6)]), "Large total across the report")

    if t:
        others = converging.get(t, set()) - {src}
        if others:
            s.add(15, f"Also bought by {', '.join(sorted(others))} in the last 30 days")
        if side in ("buy", "new", "add"):
            health_points(s, (health or {}).get(t))

    when = e.get("disclosed_on") or e.get("traded_on")
    try:
        age = (dt.date.today() - dt.date.fromisoformat(when)).days
        if age > 30:
            s.add(-min(20, (age - 30) // 3), f"Disclosed {age} days ago")
    except (TypeError, ValueError):
        pass
    return max(0, min(100, s.total)), s.why


def context(db) -> tuple[dict, dict]:
    """Convergence across sources and insider clusters, over the last 30 days."""
    recent = (dt.date.today() - dt.timedelta(days=30)).isoformat()
    rows = db.query("SELECT source, ticker, actor, side, detail FROM events WHERE ticker IS NOT NULL AND side IN ('buy','new','add') "
                    "AND COALESCE(disclosed_on, traded_on, '') >= ?", (recent,))
    converging: dict[str, set[str]] = {}
    buyers: dict[str, set[str]] = {}
    execs: dict[str, set[str]] = {}
    for r in rows:
        converging.setdefault(r["ticker"], set()).add(r["source"])
        if r["source"] == "insider":
            buyers.setdefault(r["ticker"], set()).add(r["actor"])
            if is_exec((r["detail"] or {}).get("role", "")):
                execs.setdefault(r["ticker"], set()).add(r["actor"])
    return converging, {t: {"n": len(a), "execs": len(execs.get(t, ()))} for t, a in buyers.items()}


def rescore_all(db) -> None:
    """Recompute scores for the last 120 days (convergence and health change as data arrives)."""
    since = (dt.date.today() - dt.timedelta(days=120)).isoformat()
    rows = db.query("SELECT * FROM events WHERE COALESCE(disclosed_on, traded_on, '9999') >= ?", (since,))
    converging, cluster = context(db)
    health: dict[str, dict] = {}
    for r in rows:
        t = r.get("ticker")
        if t and t not in health:
            health[t] = db.cache_get(f"health:{t}", 7 * 86400) or {}
    for r in rows:
        sc, why = score(r, converging, cluster, health)
        if sc != r["score"] or why != r["reasons"]:
            db.update_score(r["id"], sc, why)
