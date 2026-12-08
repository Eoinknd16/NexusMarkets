"""Company insiders buying their own shares: SEC Form 4, straight from EDGAR (free, no key).

Insiders must file within 2 business days, so this is the freshest signal here.
Only open-market purchases (transaction code P) are kept by default; sales are
mostly routine (tax, diversification, pre-planned 10b5-1 schedules).
"""
from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET

from .. import net
from ..config import settings
from ..db import Event

log = logging.getLogger(__name__)
ATOM = "{http://www.w3.org/2005/Atom}"
FEED = "https://www.sec.gov/cgi-bin/browse-edgar"


def parse_feed(xml_text: str) -> list[dict]:
    """Latest-filings Atom feed -> [{accession, cik, index_url, filed}] for Form 4 only."""
    root = ET.fromstring(xml_text)
    out, seen = [], set()
    for entry in root.iter(f"{ATOM}entry"):
        cat = entry.find(f"{ATOM}category")
        term = (cat.get("term") if cat is not None else "") or ""
        if term not in ("4", "4/A"):  # type=4 also returns 424B2, 425 ... (prefix match)
            continue
        link = entry.find(f"{ATOM}link")
        href = link.get("href") if link is not None else ""
        m = re.search(r"/data/(\d+)/(\d{18})/", href)
        if not m:
            continue
        acc = m.group(2)
        if acc in seen:  # each filing is listed twice: once for the issuer, once for the insider
            continue
        seen.add(acc)
        summary = entry.findtext(f"{ATOM}summary") or ""
        filed = re.search(r"Filed:\s*</b>\s*(\d{4}-\d{2}-\d{2})|Filed:\s*(\d{4}-\d{2}-\d{2})", summary)
        out.append({
            "accession": acc, "cik": m.group(1), "index_url": href,
            "filed": (filed.group(1) or filed.group(2)) if filed else None,
        })
    return out


def _v(el: ET.Element | None, path: str) -> str | None:
    if el is None:
        return None
    node = el.find(path)
    if node is None:
        return None
    val = node.findtext("value")
    if val is None:
        val = node.text
    return val.strip() if val and val.strip() else None


def _f(s: str | None) -> float | None:
    try:
        return float(s.replace(",", "")) if s else None
    except ValueError:
        return None


def parse_form4(xml_text: str) -> dict | None:
    """Form 4 XML -> issuer, insider, role and its transactions."""
    xml_text = re.sub(r'\sxmlns(:\w+)?="[^"]+"', "", xml_text, count=1)
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    if root.tag != "ownershipDocument":
        return None
    issuer = root.find("issuer")
    owner = root.find("reportingOwner")
    rel = owner.find("reportingOwnerRelationship") if owner is not None else None
    roles = []
    if rel is not None:
        if (rel.findtext("isOfficer") or "").strip() in ("1", "true"):
            roles.append((rel.findtext("officerTitle") or "Officer").strip())
        if (rel.findtext("isDirector") or "").strip() in ("1", "true"):
            roles.append("Director")
        if (rel.findtext("isTenPercentOwner") or "").strip() in ("1", "true"):
            roles.append("10% owner")
    txs = []
    for t in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        code = (t.findtext("transactionCoding/transactionCode") or "").strip()
        shares = _f(_v(t, "transactionAmounts/transactionShares"))
        price = _f(_v(t, "transactionAmounts/transactionPricePerShare"))
        txs.append({
            "code": code,
            "date": _v(t, "transactionDate"),
            "shares": shares,
            "price": price,
            "value": (shares or 0) * (price or 0),
            "acq_disp": _v(t, "transactionAmounts/transactionAcquiredDisposedCode"),
            "owned_after": _f(_v(t, "postTransactionAmounts/sharesOwnedFollowingTransaction")),
            "security": _v(t, "securityTitle"),
        })
    return {
        "issuer_name": (issuer.findtext("issuerName") or "").strip() if issuer is not None else "",
        "issuer_cik": (issuer.findtext("issuerCik") or "").strip() if issuer is not None else "",
        "symbol": (issuer.findtext("issuerTradingSymbol") or "").strip().upper() if issuer is not None else "",
        "owner_name": (owner.findtext("reportingOwnerId/rptOwnerName") or "").strip() if owner is not None else "",
        "owner_cik": (owner.findtext("reportingOwnerId/rptOwnerCik") or "").strip() if owner is not None else "",
        "roles": roles,
        "transactions": txs,
    }


def summarize(acc: str, form: dict, url: str, filed: str | None, include_sales: bool = False,
              min_value: float = 0) -> list[Event]:
    """Collapse a filing's purchases (and optionally sales) into one event per side."""
    out = []
    for side, code in (("buy", "P"), ("sell", "S")):
        if side == "sell" and not include_sales:
            continue
        txs = [t for t in form["transactions"] if t["code"] == code]
        if not txs:
            continue
        value = sum(t["value"] for t in txs)
        if value < min_value:
            continue
        shares = sum(t["shares"] or 0 for t in txs)
        avg = value / shares if shares else None
        owned_after = txs[-1]["owned_after"]
        pct_more = None
        if side == "buy" and owned_after and owned_after > shares:
            pct_more = round(100 * shares / (owned_after - shares), 1)
        role = ", ".join(form["roles"]) or "Insider"
        name = form["owner_name"].title()
        sym = form["symbol"] or None
        title = f"{name} ({role}) {'bought' if side == 'buy' else 'sold'} ${value:,.0f} of {sym or form['issuer_name']}"
        out.append(Event(
            id=f"insider:{acc}:{side}", source="insider", actor=name, side=side, title=title, ticker=sym,
            asset=form["issuer_name"], amount_low=value, amount_high=value,
            traded_on=min((t["date"] for t in txs if t["date"]), default=None), disclosed_on=filed, url=url,
            detail={
                "role": role, "roles": form["roles"], "shares": shares, "avg_price": avg,
                "owned_after": owned_after, "stake_increase_pct": pct_more, "trades": len(txs),
                "issuer_cik": form["issuer_cik"], "owner_cik": form.get("owner_cik"),
                "independent_director": bool(form["roles"]) and form["roles"] == ["Director"],
            },
        ))
    return out


async def form4_xml(cik: str, acc: str) -> str | None:
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc}"
    idx = (await net.get(f"{base}/index.json")).json()
    names = [i["name"] for i in idx.get("directory", {}).get("item", []) if i["name"].lower().endswith(".xml")]
    # The filing folder can also hold fee exhibits as XML; the root element check in parse_form4 sorts them out.
    for name in sorted(names, key=lambda n: (("form4" not in n.lower() and "doc4" not in n.lower()), n)):
        text = (await net.get(f"{base}/{name}")).text
        if "<ownershipDocument" in text:
            return text
    return None


async def collect(db) -> list[Event]:
    if not settings.sec_ready:
        log.warning("insiders: set SEC_USER_AGENT (\"Your Name you@email\") to use SEC EDGAR")
        return []
    events: list[Event] = []
    seen_raw = db.get_kv("insider_seen", "")
    seen_list = seen_raw.split(",") if seen_raw else []
    seen = set(seen_list)
    filings: list[dict] = []
    for page in range(settings.insider_pages):
        r = await net.get(FEED, params={
            "action": "getcurrent", "type": "4", "company": "", "dateb": "", "owner": "include",
            "start": page * 100, "count": 100, "output": "atom",
        })
        batch = parse_feed(r.text)
        filings.extend(batch)
        if batch and all(f["accession"] in seen for f in batch):
            break
    include_sales = settings.insider_include_sales
    for f in filings:
        if f["accession"] in seen:
            continue
        seen.add(f["accession"])
        seen_list.append(f["accession"])
        try:
            xml_text = await form4_xml(f["cik"], f["accession"])
            form = parse_form4(xml_text) if xml_text else None
        except Exception as e:  # one bad filing shouldn't stop the rest
            log.debug("form4 %s: %s", f["accession"], e)
            continue
        if form:
            events.extend(summarize(f["accession"], form, f["index_url"], f["filed"], include_sales, settings.insider_min_value))
    db.set_kv("insider_seen", ",".join(seen_list[-3000:]))
    log.info("insiders: %d filings checked, %d events", len(filings), len(events))
    return events
