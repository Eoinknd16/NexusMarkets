"""Donald Trump's periodic transaction reports (OGE Form 278-T) from the Office of Government Ethics.

These come out in batches, weeks or months after the trades, as scanned PDFs.
Every new report becomes an alert with the link. Then a best-effort pass reads
the PDF's text layer (OCR quality varies) and pulls out stock trades it can match
to a ticker. Treat those rows as a guide and check the PDF for anything important.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
import os
import re
import tempfile
from urllib.parse import urljoin

from .. import names, net
from ..db import Event
from .congress import parse_amount

log = logging.getLogger(__name__)
API = "https://extapps2.oge.gov/201/Presiden.nsf/API.xsp/v3/rest"
BASE = "https://extapps2.oge.gov"


def trump_docs(payload: dict) -> list[dict]:
    out = []
    for rec in payload.get("data", []):
        if not (rec.get("name") or "").lower().startswith("trump, donald"):
            continue
        m = re.search(r'href=["\']([^"\']+)["\']', rec.get("type") or "")
        if not m:
            continue
        url = urljoin(BASE + "/", m.group(1).replace("&amp;", "&"))
        kind = re.sub(r"<[^>]+>|\(.*?\)", "", rec.get("type") or "").strip()
        out.append({"url": url, "kind": kind or "278", "date": (rec.get("docDate") or "")[:10]})
    return out


_ROW = re.compile(
    r"(?P<desc>[A-Za-z][^\n]{2,80}?)\s+(?P<type>purchase|sale|exchange)\w*\s*(?:\((?:partial|full)\))?\s+"
    r"(?P<date>\d{1,2}\s*/\s*\d{1,2}\s*/\s*\d{4})\s+(?:yes|no|yos|vas|ves|voa|vos)?\s*"
    r"(?P<amount>[$S]?\s?[\d,. ]+\s*[-–•~]\s*[$S]?\s?[\d,. ]+|over\s*\$?[\d,. ]+)",
    re.IGNORECASE,
)


def parse_rows(text: str) -> list[dict]:
    rows = []
    for m in _ROW.finditer(text):
        desc = re.sub(r"^\d+\s+", "", m.group("desc")).strip(" .-")
        try:
            mo, d, y = [int(x) for x in re.sub(r"\s", "", m.group("date")).split("/")]
            date = dt.date(y, mo, d).isoformat()
        except ValueError:
            date = None
        amount = re.sub(r"(\d)[ .](\d{3})", r"\1,\2", m.group("amount").replace("S", "$"))
        lo, hi = parse_amount(amount)
        rows.append({"desc": desc, "type": m.group("type").lower(), "date": date, "lo": lo, "hi": hi})
    return rows


def to_events(doc: dict, rows: list[dict]) -> list[Event]:
    """Group matched equity rows into one event per ticker and side."""
    groups: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        if re.search(r"\d\.\d+\s*%|due\s|bond|note|treas|municip|rev\b|fnma|fhlmc|gnma", r["desc"], re.I):
            continue  # bonds and notes
        sym = names.index.match(r["desc"])
        if not sym:
            continue
        side = "buy" if r["type"].startswith("purch") else "sell" if r["type"].startswith("sale") else "other"
        groups.setdefault((sym, side), []).append(r)
    events = []
    for (sym, side), rs in groups.items():
        lo = sum(r["lo"] or 0 for r in rs)
        hi = sum(r["hi"] or r["lo"] or 0 for r in rs)
        dates = sorted(r["date"] for r in rs if r["date"])
        verb = "bought" if side == "buy" else "sold" if side == "sell" else "traded"
        events.append(Event(
            id=f"trump:{hashlib.sha1(doc['url'].encode()).hexdigest()[:12]}:{sym}:{side}",
            source="trump", actor="Donald J. Trump", side=side, ticker=sym, asset=rs[0]["desc"],
            title=f"Trump's accounts {verb} {sym} ({len(rs)} trade{'s' if len(rs) > 1 else ''}, ${lo:,.0f}–${hi:,.0f})",
            amount_low=lo, amount_high=hi, traded_on=dates[0] if dates else None, disclosed_on=doc["date"] or None,
            url=doc["url"], detail={"trades": len(rs), "last_trade": dates[-1] if dates else None,
                                    "parsed_from_scan": True, "report": doc["kind"]},
        ))
    return events


async def _pdf_text(url: str) -> str:
    data = (await net.get(url)).content
    with tempfile.TemporaryDirectory() as d:
        pdf = os.path.join(d, "r.pdf")
        with open(pdf, "wb") as f:
            f.write(data)
        proc = await asyncio.create_subprocess_exec("pdftotext", "-layout", pdf, "-",
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await proc.communicate()
    return out.decode("utf-8", "ignore")


async def collect(db) -> list[Event]:
    payload = (await net.get(API, headers={"Accept": "application/json"})).json()
    docs = trump_docs(payload)
    first_run = not db.get_kv("trump_seen")
    seen = set((db.get_kv("trump_seen") or "").split("\n")) - {""}
    await names.ensure_loaded(db)
    events: list[Event] = []
    for doc in sorted(docs, key=lambda d: d["date"]):
        if doc["url"] in seen:
            continue
        seen.add(doc["url"])
        # On the very first run only read reports from the last 6 months, not years of history.
        if first_run and doc["date"] and doc["date"] < (dt.date.today() - dt.timedelta(days=180)).isoformat():
            continue
        alert = Event(
            id="trump:doc:" + hashlib.sha1(doc["url"].encode()).hexdigest()[:16], source="trump",
            actor="Donald J. Trump", side="filing", title=f"New Trump disclosure posted: {doc['kind']} ({doc['date']})",
            disclosed_on=doc["date"] or None, url=doc["url"], detail={"report": doc["kind"]},
        )
        parsed: list[Event] = []
        if "278" in doc["kind"] or doc["url"].lower().endswith(".pdf"):
            try:
                parsed = to_events(doc, parse_rows(await _pdf_text(doc["url"])))
            except Exception as e:
                log.warning("trump pdf %s: %s", doc["url"], e)
        alert.detail["stock_rows_found"] = len(parsed)
        events.append(alert)
        events.extend(parsed)
    db.set_kv("trump_seen", "\n".join(sorted(seen)))
    log.info("trump: %d events", len(events))
    return events
