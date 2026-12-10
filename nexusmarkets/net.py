"""Shared HTTP client with polite per-host pacing (SEC allows at most 10 requests a second)."""
from __future__ import annotations

import asyncio
import contextvars
import time
from urllib.parse import urlparse

import httpx

from .config import settings

BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

_client: httpx.AsyncClient | None = None
_last_hit: dict[str, float] = {}
_locks: dict[str, asyncio.Lock] = {}
MIN_GAP = {"www.sec.gov": 0.15, "data.sec.gov": 0.15, "query2.finance.yahoo.com": 0.6, "finnhub.io": 1.05, "api.nasdaq.com": 0.5, "api.tiingo.com": 0.3, "live.trading212.com": 1.1, "demo.trading212.com": 1.1}


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(30.0), follow_redirects=True)
    return _client


def _headers_for(host: str, extra: dict[str, str] | None) -> dict[str, str]:
    h = {"Accept-Encoding": "gzip, deflate"}
    if host.endswith("sec.gov"):
        h["User-Agent"] = settings.sec_user_agent or "NexusMarkets set-SEC_USER_AGENT@example.com"
    elif host.endswith("wikipedia.org"):  # Wikimedia asks bots to say who they are
        h["User-Agent"] = f"NexusMarkets/1.0 ({settings.sec_user_agent or 'personal use'})"
    else:
        h["User-Agent"] = BROWSER_UA
    if extra:
        h.update(extra)
    return h


# Background work (the nightly scan, building picks) runs as "low priority": it waits while anything you
# opened in the app is queued for the same site, and it leaves headroom under Finnhub's 60-a-minute limit
# so pages stay quick while a scan runs.
LOW = contextvars.ContextVar("nexus_low_priority", default=False)
LOW_GAP = {"finnhub.io": 1.4}
_high_waiting: dict[str, int] = {}


async def get(url: str, headers: dict[str, str] | None = None, params: dict | None = None) -> httpx.Response:
    host = urlparse(url).netloc
    lock = _locks.setdefault(host, asyncio.Lock())
    low = LOW.get()
    if low:
        while True:
            while _high_waiting.get(host, 0) > 0:
                await asyncio.sleep(0.25)
            await lock.acquire()
            if _high_waiting.get(host, 0) == 0:
                break
            lock.release()  # someone using the app is waiting for this site: let them go first
            await asyncio.sleep(0)
    else:
        _high_waiting[host] = _high_waiting.get(host, 0) + 1
        try:
            await lock.acquire()
        finally:
            _high_waiting[host] -= 1
    try:
        gap = max(MIN_GAP.get(host, 0), LOW_GAP.get(host, 0) if low else 0)
        wait = _last_hit.get(host, 0) + gap - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        _last_hit[host] = time.monotonic()
    finally:
        lock.release()
    # Price/quote sites get a short timeout so one that ignores us doesn't hold everything up.
    fast = any(h in host for h in ("yahoo.com", "stooq.com", "finnhub.io", "nasdaq.com", "tiingo.com"))
    r = await client().get(url, headers=_headers_for(host, headers), params=params,
                           timeout=10.0 if fast else httpx.USE_CLIENT_DEFAULT)
    if r.status_code >= 400:
        # Say where it failed without the query string, which can hold API keys.
        raise HttpError(r.status_code, f"HTTP {r.status_code} from {host}{urlparse(url).path}")
    return r


async def send(method: str, url: str, headers: dict[str, str] | None = None, json: dict | None = None) -> httpx.Response:
    """POST/DELETE with the same spacing and error rules as get(). Never retried: order calls are not idempotent."""
    host = urlparse(url).netloc
    lock = _locks.setdefault(host, asyncio.Lock())
    async with lock:
        wait = _last_hit.get(host, 0) + MIN_GAP.get(host, 0) - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        _last_hit[host] = time.monotonic()
    r = await client().request(method, url, headers=_headers_for(host, headers), json=json, timeout=20.0)
    if r.status_code >= 400:
        detail = ""
        try:
            body = r.json()
            detail = body.get("message") or body.get("code") or body.get("type") or "" if isinstance(body, dict) else ""
        except Exception:
            pass
        raise HttpError(r.status_code, f"HTTP {r.status_code} from {host}{urlparse(url).path}" + (f": {detail}" if detail else ""))
    return r


class HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None
