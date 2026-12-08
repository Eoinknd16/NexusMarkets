"""What famous funds hold: 13F filings from SEC EDGAR, compared with the quarter before.

13Fs are filed up to 45 days after each quarter ends, so they show positions
that may already have changed. Useful for "who's piling into what", not timing.
"""
from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET

from .. import names, net
from ..config import settings
from ..db import Event

log = logging.getLogger(__name__)


def latest_13f(submissions: dict, n: int = 2) -> list[dict]:
    r = submissions.get("filings", {}).get("recent", {})
    out = []
    for i, form in enumerate(r.get("form", [])):
        if form == "13F-HR":
            out.append({
                "accession": r["accessionNumber"][i],
                "filed": r["filingDate"][i],
                "period": (r.get("reportDate") or [None] * (i + 1))[i],
            })
        if len(out) == n:
            break
    return out


def parse_infotable(xml_text: str) -> dict[str, dict]:
    """13F information table -> {cusip: {name, value, shares, put_call}} (summed across lines)."""
    xml_text = re.sub(r'\sxmlns(:\w+)?="[^"]+"', "", xml_text)
    xml_text = re.sub(r"<(/?)\w+:", r"<\1", xml_text)  # drop ns prefixes like <ns1:infoTable>
    xml_text = re.sub(r'\s[\w.-]+:[\w.-]+="[^"]*"', "", xml_text)  # and prefixed attributes like xsi:schemaLocation
    root = ET.fromstring(xml_text)
    out: dict[str, dict] = {}
    for it in root.iter("infoTable"):
        cusip = (it.findtext("cusip") or "").strip().upper()
        put_call = (it.findtext("putCall") or "").strip()
        key = cusip + (":" + put_call if put_call else "")
        value = float((it.findtext("value") or "0").replace(",", "") or 0)
        shares = float((it.findtext("shrsOrPrnAmt/sshPrnamt") or "0").replace(",", "") or 0)
        row = out.setdefault(key, {"name": (it.findtext("nameOfIssuer") or "").strip(), "value": 0.0,
                                   "shares": 0.0, "put_call": put_call or None, "cusip": cusip})
        row["value"] += value
        row["shares"] += shares
    return out


def diff(fund: str, cik: str, cur: dict, prev: dict, filing: dict, url: str) -> list[Event]:
    total = sum(r["value"] for r in cur.values()) or 1.0
    events = []
    for key in set(cur) | set(prev):
        c, p = cur.get(key), prev.get(key)
        row = c or p
        if c and not p:
            side, change = "new", c["value"]
        elif p and not c:
            side, change = "exit", -p["value"]
        else:
            if not p["shares"]:
                continue
            ratio = c["shares"] / p["shares"] - 1
            if abs(ratio) < 0.25:
                continue
            side, change = ("add" if ratio > 0 else "trim"), c["value"] - p["value"]
        weight = (c["value"] / total) if c else 0.0
        # Skip crumbs: under 0.5% of the portfolio and not a large exit.
        if weight < 0.005 and not (side == "exit" and p and p["value"] / (sum(r["value"] for r in prev.values()) or 1) >= 0.005):
            continue
        sym = names.index.match(row["name"])
        verb = {"new": "opened a new position in", "exit": "sold out of", "add": "added to", "trim": "cut"}[side]
        label = sym or row["name"].title()
        if row["put_call"]:
            label += f" ({row['put_call'].lower()} options)"
        pct = ""
        if side in ("add", "trim"):
            pct = f" ({(c['shares'] / p['shares'] - 1) * 100:+.0f}% shares)"
        events.append(Event(
            id=f"fund:{cik}:{filing['accession']}:{key}", source="fund", actor=fund, side=side,
            title=f"{fund} {verb} {label}{pct}", ticker=sym, asset=row["name"],
            amount_low=abs(change), amount_high=abs(change), traded_on=filing.get("period"),
            disclosed_on=filing["filed"], url=url,
            detail={"portfolio_weight_pct": round(weight * 100, 2), "value_now": c["value"] if c else 0,
                    "value_before": p["value"] if p else 0, "shares_now": c["shares"] if c else 0,
                    "shares_before": p["shares"] if p else 0, "cusip": row["cusip"], "put_call": row["put_call"],
                    "quarter_end": filing.get("period")},
        ))
    return events


async def _infotable(cik: str, accession: str) -> tuple[dict, str]:
    acc = accession.replace("-", "")
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc}"
    idx = (await net.get(f"{base}/index.json")).json()
    xmls = [i["name"] for i in idx.get("directory", {}).get("item", []) if i["name"].lower().endswith(".xml")]
    for name in sorted(xmls, key=lambda n: ("primary_doc" in n.lower(), n)):
        text = (await net.get(f"{base}/{name}")).text
        if "infoTable" in text:
            return parse_infotable(text), f"{base}/"
    return {}, f"{base}/"


async def collect(db) -> list[Event]:
    if not settings.sec_ready:
        log.warning("funds: set SEC_USER_AGENT to use SEC EDGAR")
        return []
    await names.ensure_loaded(db)
    events: list[Event] = []
    for fund, cik in settings.funds:
        try:
            subs = (await net.get(f"https://data.sec.gov/submissions/CIK{cik}.json")).json()
            filings = latest_13f(subs)
            if len(filings) < 2:
                continue
            latest = filings[0]["accession"]
            if db.get_kv(f"fund_done:{cik}") == latest:
                continue
            cur, url = await _infotable(cik, filings[0]["accession"])
            prev, _ = await _infotable(cik, filings[1]["accession"])
            if not cur:
                continue
            events.extend(diff(fund, cik, cur, prev, filings[0], url))
            db.set_kv(f"fund_done:{cik}", latest)
        except Exception as e:
            log.warning("funds %s: %s", fund, e)
    log.info("funds: %d events", len(events))
    return events
