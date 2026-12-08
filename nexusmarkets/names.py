"""Matching company names in filings ("APPLE INC", "Alphabet Inc. Class A") to ticker symbols.

Uses SEC's free company_tickers.json list. 13F filings and Trump's 278-T forms name
companies rather than giving tickers, so this is how they get a symbol.
"""
from __future__ import annotations

import re

from . import net

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"

_SUFFIXES = {
    "INC", "INCORPORATED", "CORP", "CORPORATION", "CO", "COMPANY", "LTD", "LIMITED", "PLC", "LLC", "LP",
    "HOLDINGS", "HOLDING", "HLDGS", "GROUP", "GRP", "NV", "SA", "AG", "SE", "THE", "CL", "CLASS", "A", "B", "C",
    "COM", "COMMON", "STOCK", "SHS", "ORD", "NEW", "DEL", "ADR", "SPONSORED", "ADS", "CAP", "STK",
}


def normalize(name: str) -> str:
    s = re.sub(r"[^A-Z0-9 ]", " ", name.upper().replace("&", " AND "))
    words = [w for w in s.split() if w not in _SUFFIXES]
    return " ".join(words)


class NameIndex:
    def __init__(self) -> None:
        self.by_norm: dict[str, str] = {}
        self.by_first2: dict[str, str] = {}
        self.symbols: set[str] = set()
        self.cik: dict[str, str] = {}     # symbol -> 10-digit CIK
        self.title: dict[str, str] = {}   # symbol -> SEC company name

    def load(self, data: dict) -> None:
        # The SEC file lists a company's main share class first, so keep the first symbol seen.
        for row in data.values():
            sym, title = row.get("ticker"), row.get("title") or ""
            if not sym:
                continue
            self.symbols.add(sym.upper())
            if row.get("cik_str"):
                self.cik.setdefault(sym.upper(), str(row["cik_str"]).zfill(10))
                self.title.setdefault(sym.upper(), title)
            n = normalize(title)
            if n:
                self.by_norm.setdefault(n, sym.upper())
                key2 = " ".join(n.split()[:2])
                self.by_first2.setdefault(key2, sym.upper())

    def match(self, name: str) -> str | None:
        n = normalize(name)
        if not n:
            return None
        if n in self.by_norm:
            return self.by_norm[n]
        words = n.split()
        if len(words) >= 2 and " ".join(words[:2]) in self.by_first2:
            return self.by_first2[" ".join(words[:2])]
        if len(words) == 1 and words[0] in self.by_first2:
            return self.by_first2[words[0]]
        # A ticker written in brackets, e.g. "NVIDIA CORP (NVDA)".
        m = re.search(r"\(([A-Z]{1,5}(?:[.-][A-Z])?)\)", name.upper())
        if m and m.group(1) in self.symbols:
            return m.group(1)
        return None


index = NameIndex()


async def ensure_loaded(db) -> None:
    if index.by_norm:
        return
    data = db.cache_get("sec_company_tickers", 7 * 86400)
    if data is None:
        data = (await net.get(TICKERS_URL)).json()
        db.cache_put("sec_company_tickers", data)
    index.load(data)
