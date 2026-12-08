"""Is a stock on Trading 212? Reads T212's instrument list once a day with a read-only API key.

Nothing here can place or change orders: the only call made is GET /equity/metadata/instruments.
"""
from __future__ import annotations

import base64
import logging

from .. import net
from ..config import settings

log = logging.getLogger(__name__)


def _auth() -> dict[str, str]:
    if settings.t212_secret:  # newer keys: key + secret as HTTP Basic
        tok = base64.b64encode(f"{settings.t212_key}:{settings.t212_secret}".encode()).decode()
        return {"Authorization": f"Basic {tok}"}
    return {"Authorization": settings.t212_key}  # older single keys


def to_rows(items: list[dict]) -> list[dict]:
    rows = []
    for i in items:
        if i.get("type") not in ("STOCK", "ETF"):
            continue
        short = (i.get("shortName") or "").upper()
        if not short:
            continue
        rows.append({"symbol": short, "ticker": i.get("ticker"), "name": i.get("name"), "isin": i.get("isin"),
                     "currency": i.get("currencyCode"), "type": i.get("type")})
    return rows


def availability(db, sym: str | None) -> dict | None:
    """None = unknown (no key yet); else {available, ticker, name}."""
    if not sym or not settings.t212_key or db.t212_count() == 0:
        return None
    hits = db.t212_lookup(sym)
    if not hits:
        return {"available": False}
    # Prefer the US listing: congress/insider/13F tickers are US symbols.
    hits.sort(key=lambda h: (not (h["ticker"] or "").endswith("_US_EQ"), h["currency"] != "USD"))
    h = hits[0]
    return {"available": True, "ticker": h["ticker"], "name": h["name"], "currency": h["currency"]}


async def refresh(db) -> int:
    if not settings.t212_key:
        return 0
    host = "demo" if settings.t212_env == "demo" else "live"
    r = await net.get(f"https://{host}.trading212.com/api/v0/equity/metadata/instruments", headers=_auth())
    rows = to_rows(r.json())
    if rows:
        db.replace_t212(rows)
    log.info("t212: %d instruments", len(rows))
    return len(rows)
