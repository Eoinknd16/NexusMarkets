"""SQLite storage. One table of events (every trade/filing from every source) plus small caches."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field, asdict
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id            TEXT PRIMARY KEY,
    source        TEXT NOT NULL,      -- congress | insider | fund | trump
    ticker        TEXT,               -- plain symbol, e.g. NVDA (may be NULL for unmatched filings)
    actor         TEXT NOT NULL,      -- who traded: member, insider, fund, "Donald J. Trump"
    side          TEXT NOT NULL,      -- buy | sell | new | exit | add | trim | filing | other
    asset         TEXT,               -- asset name as filed
    amount_low    REAL,
    amount_high   REAL,
    traded_on     TEXT,               -- YYYY-MM-DD
    disclosed_on  TEXT,               -- YYYY-MM-DD
    title         TEXT NOT NULL,
    detail        TEXT NOT NULL DEFAULT '{}',
    url           TEXT,
    score         INTEGER NOT NULL DEFAULT 0,
    reasons       TEXT NOT NULL DEFAULT '[]',
    created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_events_ticker ON events(ticker);
CREATE INDEX IF NOT EXISTS ix_events_created ON events(created_at);
CREATE INDEX IF NOT EXISTS ix_events_disclosed ON events(disclosed_on);

CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS t212 (
    symbol     TEXT NOT NULL,         -- shortName upper-cased
    ticker     TEXT NOT NULL,         -- e.g. AAPL_US_EQ
    name       TEXT,
    isin       TEXT,
    currency   TEXT,
    type       TEXT
);
CREATE INDEX IF NOT EXISTS ix_t212_symbol ON t212(symbol);

CREATE TABLE IF NOT EXISTS cache (k TEXT PRIMARY KEY, v TEXT NOT NULL, at REAL NOT NULL);
"""


@dataclass
class Event:
    id: str
    source: str
    actor: str
    side: str
    title: str
    ticker: str | None = None
    asset: str | None = None
    amount_low: float | None = None
    amount_high: float | None = None
    traded_on: str | None = None
    disclosed_on: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    url: str | None = None
    score: int = 0
    reasons: list[str] = field(default_factory=list)
    created_at: float = 0.0

    def row(self) -> dict[str, Any]:
        d = asdict(self)
        d["detail"] = json.dumps(self.detail)
        d["reasons"] = json.dumps(self.reasons)
        d["created_at"] = self.created_at or time.time()
        return d


def row_to_dict(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    d["detail"] = json.loads(d.get("detail") or "{}")
    d["reasons"] = json.loads(d.get("reasons") or "[]")
    return d


class Db:
    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.lock = threading.Lock()

    # ---- events ---------------------------------------------------------------
    def upsert_events(self, events: Iterable[Event]) -> list[Event]:
        """Insert events that aren't stored yet. Returns only the new ones."""
        new: list[Event] = []
        with self.lock, self.conn:
            for e in events:
                exists = self.conn.execute("SELECT 1 FROM events WHERE id=?", (e.id,)).fetchone()
                if exists:
                    continue
                row = e.row()
                cols = ",".join(row)
                self.conn.execute(f"INSERT INTO events ({cols}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
                new.append(e)
        return new

    def update_score(self, event_id: str, score: int, reasons: list[str]) -> None:
        with self.lock, self.conn:
            self.conn.execute("UPDATE events SET score=?, reasons=? WHERE id=?", (score, json.dumps(reasons), event_id))

    def set_detail(self, event_id: str, detail: dict) -> None:
        with self.lock, self.conn:
            self.conn.execute("UPDATE events SET detail=? WHERE id=?", (json.dumps(detail), event_id))

    def query(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        with self.lock:
            return [row_to_dict(r) if "detail" in r.keys() else dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def feed(self, limit: int = 50, source: str | None = None, min_score: int = 0,
             since: float | None = None, ticker: str | None = None) -> list[dict[str, Any]]:
        where, args = ["score >= ?"], [min_score]
        if source:
            where.append("source = ?"); args.append(source)
        if since:
            where.append("created_at > ?"); args.append(since)
        if ticker:
            where.append("ticker = ?"); args.append(ticker.upper())
        sql = (f"SELECT * FROM events WHERE {' AND '.join(where)} "
               "ORDER BY COALESCE(disclosed_on, traded_on) DESC, created_at DESC LIMIT ?")
        args.append(limit)
        return self.query(sql, tuple(args))

    # ---- key/value + cache ----------------------------------------------------------
    def get_kv(self, k: str, default: str | None = None) -> str | None:
        with self.lock:
            r = self.conn.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return r["v"] if r else default

    def set_kv(self, k: str, v: str) -> None:
        with self.lock, self.conn:
            self.conn.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))

    def cache_get(self, k: str, max_age: float) -> Any | None:
        with self.lock:
            r = self.conn.execute("SELECT v, at FROM cache WHERE k=?", (k,)).fetchone()
        if r and time.time() - r["at"] < max_age:
            return json.loads(r["v"])
        return None

    def cache_put(self, k: str, v: Any) -> None:
        with self.lock, self.conn:
            self.conn.execute("INSERT INTO cache(k,v,at) VALUES(?,?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v, at=excluded.at",
                              (k, json.dumps(v), time.time()))

    # ---- Trading 212 instruments ------------------------------------------------------
    def replace_t212(self, rows: list[dict[str, Any]]) -> None:
        with self.lock, self.conn:
            self.conn.execute("DELETE FROM t212")
            self.conn.executemany(
                "INSERT INTO t212(symbol,ticker,name,isin,currency,type) VALUES(?,?,?,?,?,?)",
                [(r["symbol"], r["ticker"], r.get("name"), r.get("isin"), r.get("currency"), r.get("type")) for r in rows],
            )

    def t212_lookup(self, symbol: str) -> list[dict[str, Any]]:
        variants = {symbol.upper(), symbol.upper().replace("-", "."), symbol.upper().replace(".", "")}
        q = ",".join("?" * len(variants))
        with self.lock:
            return [dict(r) for r in self.conn.execute(f"SELECT * FROM t212 WHERE symbol IN ({q})", tuple(variants)).fetchall()]

    def t212_count(self) -> int:
        with self.lock:
            return self.conn.execute("SELECT COUNT(*) AS n FROM t212").fetchone()["n"]
