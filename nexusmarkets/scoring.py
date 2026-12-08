"""An 'interest' score (0-100) for each event, built from plain facts so the reasons can be shown.

This ranks what's worth a look. It is not a prediction and not advice: politicians,
insiders and funds lose money too, and every one of these is disclosed after the fact.
"""
from __future__ import annotations

import datetime as dt

from .config import settings


def _size_points(hi: float | None, steps: list[tuple[float, int]]) -> int:
    for threshold, pts in steps:
        if (hi or 0) >= threshold:
            return pts
    return 0


def score(e: dict, converging: dict[str, set[str]], cluster: dict[str, int]) -> tuple[int, list[str]]:
    src, side, t = e["source"], e["side"], e.get("ticker")
    d = e.get("detail") or {}
    pts, why = 0, []

    if src == "congress":
        pts += 25
        p = _size_points(e.get("amount_high") or e.get("amount_low"), [(1_000_000, 25), (250_000, 15), (50_000, 8)])
        if p:
            pts += p; why.append(f"Large trade ({d.get('amount_range')})")
        if side == "buy":
            pts += 10; why.append("A purchase (buys tell you more than sells)")
        if any(w.lower() in (e.get("actor") or "").lower() for w in settings.watch_members):
            pts += 20; why.append("On your watch list of members")
        if d.get("is_option"):
            pts += 10; why.append("Options trade (a more deliberate bet)")
        lag = d.get("days_to_disclose")
        if lag is not None and lag <= 10:
            pts += 8; why.append(f"Disclosed quickly ({lag} days after the trade)")
        elif lag is not None and lag > 45:
            why.append(f"Disclosed late ({lag} days), so the move may be over")
    elif src == "insider":
        pts += 30
        p = _size_points(e.get("amount_high"), [(1_000_000, 25), (250_000, 15), (100_000, 6)])
        if p:
            pts += p; why.append(f"${(e.get('amount_high') or 0):,.0f} bought with their own money")
        role = (d.get("role") or "").lower()
        if any(k in role for k in ("ceo", "chief executive", "cfo", "chief financial", "president", "chair")):
            pts += 15; why.append(f"Top executive ({d.get('role')})")
        elif "director" in role:
            pts += 5; why.append("Board director")
        inc = d.get("stake_increase_pct")
        if inc and inc >= 20:
            pts += 8; why.append(f"Grew their own stake by {inc:.0f}%")
        if t and cluster.get(t, 0) >= 2:
            pts += 20; why.append(f"{cluster[t]} different insiders bought {t} in the last 30 days")
    elif src == "fund":
        pts += 22
        if side == "new":
            pts += 18; why.append("Brand-new position")
        elif side == "add":
            pts += 8; why.append("Added to an existing position")
        elif side == "exit":
            pts += 6; why.append("Sold out completely")
        w = d.get("portfolio_weight_pct") or 0
        if w >= 5:
            pts += 15; why.append(f"{w:.1f}% of the whole fund")
        elif w >= 2:
            pts += 7; why.append(f"{w:.1f}% of the fund")
    elif src == "trump":
        pts += 35 if side != "filing" else 45
        why.append("Trump disclosure" if side == "filing" else "From a Trump transaction report (read from a scan: check the PDF)")
        p = _size_points(e.get("amount_high"), [(1_000_000, 15), (250_000, 8)])
        if p:
            pts += p; why.append("Large total across the report")

    if t:
        others = converging.get(t, set()) - {src}
        if others:
            pts += 15; why.append(f"Also flagged by {', '.join(sorted(others))} in the last 30 days")

    when = e.get("disclosed_on") or e.get("traded_on")
    try:
        age = (dt.date.today() - dt.date.fromisoformat(when)).days
        if age > 30:
            pts -= min(20, (age - 30) // 3)
    except (TypeError, ValueError):
        pass
    return max(0, min(100, pts)), why


def rescore_all(db) -> None:
    """Recompute scores for the last 120 days (convergence changes as new events arrive)."""
    since = (dt.date.today() - dt.timedelta(days=120)).isoformat()
    rows = db.query("SELECT * FROM events WHERE COALESCE(disclosed_on, traded_on, '9999') >= ?", (since,))
    recent = (dt.date.today() - dt.timedelta(days=30)).isoformat()
    converging: dict[str, set[str]] = {}
    insider_buyers: dict[str, set[str]] = {}
    for r in rows:
        when = r.get("disclosed_on") or r.get("traded_on") or ""
        if not r.get("ticker") or when < recent or r["side"] not in ("buy", "new", "add"):
            continue
        converging.setdefault(r["ticker"], set()).add(r["source"])
        if r["source"] == "insider":
            insider_buyers.setdefault(r["ticker"], set()).add(r["actor"])
    cluster = {t: len(a) for t, a in insider_buyers.items()}
    for r in rows:
        s, why = score(r, converging, cluster)
        if s != r["score"] or why != r["reasons"]:
            db.update_score(r["id"], s, why)
