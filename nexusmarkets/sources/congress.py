"""US Congress stock trades (STOCK Act disclosures) via Bargo's free Congress Trades API.

Data: https://www.bargo.ai/free-apis/congress -- attribution to Bargo is required wherever it's shown.
Members have up to 45 days to disclose a trade, so this is never real time.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
import re

from .. import net
from ..config import settings
from ..db import Event

log = logging.getLogger(__name__)
BASE = "https://www.bargo.ai/free-apis/congress/v1"
ATTRIBUTION = "Congress data: Bargo (bargo.ai/free-apis/congress)"


def parse_amount(text: str | None) -> tuple[float | None, float | None]:
    """'$1,001 - $15,000' -> (1001, 15000); 'Over $50,000,000' -> (50000000, None)."""
    if not text:
        return None, None
    nums = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text)]
    if not nums:
        return None, None
    if len(nums) == 1:
        return (nums[0], None) if re.search(r"over|\+|more", text, re.I) else (nums[0], nums[0])
    return nums[0], nums[1]


def normalize_side(t: str | None) -> str:
    t = (t or "").lower()
    if "purch" in t or "buy" in t:
        return "buy"
    if "sale" in t or "sell" in t or "sold" in t:
        return "sell"
    if "exch" in t:
        return "other"
    return "other"


def to_event(row: dict) -> Event | None:
    member = row.get("member") or "Unknown member"
    ticker = (row.get("ticker") or "").strip().upper() or None
    if ticker in ("--", "N/A", "NONE"):
        ticker = None
    side = normalize_side(row.get("type"))
    lo, hi = parse_amount(row.get("amount_range"))
    traded = row.get("transaction_date")
    disclosed = row.get("disclosure_date")
    key = "|".join(str(row.get(k, "")) for k in ("member_slug", "ticker", "asset", "type", "transaction_date", "amount_range", "disclosure_date"))
    eid = "congress:" + hashlib.sha1(key.encode()).hexdigest()[:20]
    verb = {"buy": "bought", "sell": "sold"}.get(side, (row.get("type") or "traded").lower())
    what = ticker or (row.get("asset") or "an asset")
    title = f"{member} {verb} {what} ({row.get('amount_range') or 'amount not given'})"
    lag = None
    try:
        lag = (dt.date.fromisoformat(disclosed) - dt.date.fromisoformat(traded)).days
    except (TypeError, ValueError):
        pass
    return Event(
        id=eid, source="congress", actor=member, side=side, title=title, ticker=ticker,
        asset=row.get("asset"), amount_low=lo, amount_high=hi, traded_on=traded, disclosed_on=disclosed,
        url=row.get("filing_portal"),
        detail={
            "chamber": row.get("chamber"), "state": row.get("state"), "type": row.get("type"),
            "amount_range": row.get("amount_range"), "member_slug": row.get("member_slug"),
            "est_price": row.get("est_price"), "perf_pct": row.get("perf_pct"), "outcome": row.get("outcome"),
            "days_to_disclose": lag, "credit": ATTRIBUTION,
            "is_option": bool(re.search(r"option|call|put", (row.get("asset") or ""), re.I)),
        },
    )


async def collect(db) -> list[Event]:
    headers = {}
    if settings.bargo_key:
        headers = {"Authorization": f"Bearer {settings.bargo_key}", "X-API-Key": settings.bargo_key}
    limit = 250 if settings.bargo_key else 100
    # Re-read the last two weeks each time; late filings and amendments still turn up.
    since = (dt.date.today() - dt.timedelta(days=14)).isoformat()
    if not db.get_kv("congress_backfilled"):
        since = (dt.date.today() - dt.timedelta(days=85)).isoformat()
    events: list[Event] = []
    pages = 4 if settings.bargo_key else 1
    for page in range(1, pages + 1):
        r = await net.get(f"{BASE}/trades", headers=headers, params={"from": since, "limit": limit, "page": page})
        rows = r.json().get("trades") or []
        for row in rows:
            ev = to_event(row)
            if ev:
                events.append(ev)
        if len(rows) < limit:
            break
    db.set_kv("congress_backfilled", "1")
    log.info("congress: %d rows", len(events))
    return events
