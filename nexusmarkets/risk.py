"""Risk rules: how big each trade should be, limits on concentration, and a simple market filter.

Position size comes from the stop-loss: risk a fixed % of the account per trade, so a stopped-out trade
costs that much and no more. Size = (account x risk%) / (distance to the stop). Then the limits trim it.

Market weather: S&P 500 (SPY) above its 200-day average = uptrend. Below it, suggested sizes are halved and
every buy shows a warning. It's one of the simplest filters that has historically avoided the worst falls.
"""
from __future__ import annotations

import json
import statistics

from . import portfolio
from .config import settings as cfg
from .sources import market

DEFAULTS = {"risk_pct": 1.0, "max_open": 8, "max_stock_pct": 15.0, "max_sector_pct": 30.0, "spec_total_pct": 10.0,
            "max_order": 0.0, "always_stop": True, "weather_filter": True}


def settings(db) -> dict:
    s = {**DEFAULTS, **json.loads(db.get_kv("risk_settings") or "{}")}
    if not s["max_order"] and cfg.max_order_value:
        s["max_order"] = cfg.max_order_value
    return s


def save(db, changes: dict) -> dict:
    s = json.loads(db.get_kv("risk_settings") or "{}")
    for k, v in changes.items():
        if k in DEFAULTS and v is not None:
            s[k] = v
    s["risk_pct"] = max(0.1, min(5.0, float(s.get("risk_pct", 1.0))))
    db.set_kv("risk_settings", json.dumps(s))
    return settings(db)


async def weather(db) -> dict:
    c = await market.chart(db, "SPY", "2y", max_age=3600)
    closes = [v for _, v in (c or {}).get("series", [])]
    if len(closes) < 200:
        return {"state": "unknown", "text": "Not enough S&P 500 history to judge the trend"}
    ma = statistics.mean(closes[-200:])
    now = c.get("price") or closes[-1]
    gap = (now / ma - 1) * 100
    up = now >= ma
    return {"state": "up" if up else "down", "spy": round(now, 2), "ma200": round(ma, 2), "gap_pct": round(gap, 1),
            "text": f"S&P 500 is {abs(gap):.0f}% {'above' if up else 'below'} its 200-day average"}


def _sector(db, sym: str) -> str | None:
    c = db.cache_get(f"company:{sym}", 30 * 86400)
    return (c or {}).get("industry")


async def size(db, ticker: str, price: float, stop: float | None, kind: str = "real", style: str | None = None) -> dict:
    """Suggested position size (in the account's currency) and any limit it runs into."""
    s = settings(db)
    acct = await (portfolio.real(db) if kind == "real" else portfolio.paper(db))
    if acct.get("error"):
        return {"error": acct["error"]}
    cur = acct.get("currency") or "EUR"
    total = acct.get("total_value") or 0
    rates = await portfolio.fx_rates(db)
    w = await weather(db) if s["weather_filter"] else {"state": "unknown"}
    warnings, notes = [], []
    risk_amt = total * s["risk_pct"] / 100
    if stop and price and 0 < stop < price:
        dist = (price - stop) / price
        value = risk_amt / dist
        notes.append(f"Risking {s['risk_pct']:g}% ({risk_amt:,.0f} {cur}) with the stop {dist * 100:.0f}% below")
    else:
        value = total * 0.05
        dist = None
        notes.append("No stop-loss set: suggesting 5% of the account")
    if w.get("state") == "down":
        value /= 2
        warnings.append(f"Market downtrend ({w['text']}): size halved")
    caps = [(total * s["max_stock_pct"] / 100, f"max {s['max_stock_pct']:g}% in one stock")]
    if s["max_order"] and kind == "real":
        caps.append((s["max_order"], f"max order {s['max_order']:,.0f} {cur}"))
    if style == "spec":  # each high-risk bet gets at most a third of the high-risk allowance
        caps.append((total * s["spec_total_pct"] / 300, f"high-risk allowance ({s['spec_total_pct']:g}% of the account, a third per bet)"))
    cash = acct.get("cash")
    if cash is not None:
        caps.append((max(0.0, cash), "cash available"))
    for cap, why in caps:
        if value > cap:
            value = cap
            notes.append(f"Trimmed to the {why}")
    positions = acct.get("positions") or []
    if len([p for p in positions if (p.get("value") or 0) > 0]) >= s["max_open"] and not any(p["ticker"] == ticker for p in positions):
        warnings.append(f"You already have {s['max_open']} open trades (your limit)")
    sec = _sector(db, ticker)
    if sec and total:
        in_sec = sum((p.get("value") or 0) for p in positions if _sector(db, p["ticker"]) == sec)
        pct = (in_sec + value) / total * 100
        if pct > s["max_sector_pct"]:
            warnings.append(f"{sec} would be {pct:.0f}% of the account (limit {s['max_sector_pct']:g}%)")
    shares = None
    pc = portfolio.convert(price, (await _currency(db, ticker)), cur, rates) if price else None
    if pc:
        shares = value / pc
    return {"value": round(value, 2), "shares": round(shares, 3) if shares else None, "currency": cur, "risk_amount": round(risk_amt, 2),
            "risk_pct": s["risk_pct"], "stop_distance_pct": round(dist * 100, 1) if dist else None, "account_value": total,
            "weather": w, "warnings": warnings, "notes": notes, "always_stop": s["always_stop"]}


async def _currency(db, ticker: str) -> str:
    from .sources import t212
    a = t212.availability(db, ticker)
    return (a or {}).get("currency") or "USD"
