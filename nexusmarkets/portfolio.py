"""Portfolio value, for paper and real trading.

Paper: a starting balance you choose (default 10,000 EUR) plus your paper trades: cash left, open
positions at today's prices, all converted to the account currency with the ECB's daily rates.
Real: read straight from Trading 212 (account summary + open positions). Read-only: needs the API key
to have the account-data and portfolio read permissions; nothing here can place orders.

Both log one value per day so the app can draw a value-over-time chart.
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import logging
import xml.etree.ElementTree as ET

from . import journal, net
from .config import settings
from .sources import market

log = logging.getLogger(__name__)
ECB = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"

SCHEMA = """
CREATE TABLE IF NOT EXISTS portfolio_history (
    kind     TEXT NOT NULL,   -- paper | real
    day      TEXT NOT NULL,
    value    REAL NOT NULL,
    cash     REAL,
    currency TEXT,
    PRIMARY KEY (kind, day)
);
"""


def ensure(db) -> None:
    with db.lock, db.conn:
        db.conn.executescript(SCHEMA)


# ---- FX --------------------------------------------------------------------------------------------

def parse_ecb(xml_text: str) -> dict[str, float]:
    """ECB daily reference rates: how many units of each currency one euro buys."""
    rates = {"EUR": 1.0}
    for el in ET.fromstring(xml_text).iter():
        if el.get("currency") and el.get("rate"):
            rates[el.get("currency")] = float(el.get("rate"))
    return rates


async def fx_rates(db) -> dict[str, float]:
    hit = db.cache_get("ecb_rates", 12 * 3600)
    if hit:
        return hit
    try:
        rates = parse_ecb((await net.get(ECB)).text)
    except Exception as e:
        log.info("ECB rates: %s", e)
        rates = db.cache_get("ecb_rates", 30 * 86400) or {"EUR": 1.0}
    db.cache_put("ecb_rates", rates)
    return rates


def convert(amount: float, frm: str | None, to: str, rates: dict[str, float]) -> float | None:
    frm = (frm or "USD").upper()
    if frm == "GBX":  # London prices in pence
        amount, frm = amount / 100, "GBP"
    if frm == to:
        return amount
    if frm not in rates or to not in rates:
        return None
    return amount / rates[frm] * rates[to]


# ---- history -------------------------------------------------------------------------------------------

def record(db, kind: str, value: float, cash: float | None, currency: str) -> None:
    with db.lock, db.conn:
        db.conn.execute("INSERT OR REPLACE INTO portfolio_history(kind,day,value,cash,currency) VALUES(?,?,?,?,?)",
                        (kind, dt.date.today().isoformat(), round(value, 2), round(cash, 2) if cash is not None else None, currency))


def history(db, kind: str, days: int = 365) -> list[dict]:
    since = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    with db.lock:
        return [dict(r) for r in db.conn.execute(
            "SELECT day, value FROM portfolio_history WHERE kind=? AND day>=? ORDER BY day", (kind, since)).fetchall()]


# ---- paper ---------------------------------------------------------------------------------------------

def paper_settings(db) -> dict:
    s = json.loads(db.get_kv("paper_settings") or "{}")
    return {"start_cash": float(s.get("start_cash", 10000)), "currency": s.get("currency", "EUR")}


def set_paper_settings(db, start_cash: float, currency: str) -> dict:
    db.set_kv("paper_settings", json.dumps({"start_cash": start_cash, "currency": currency.upper()}))
    return paper_settings(db)


async def paper(db) -> dict:
    cfg = paper_settings(db)
    cur = cfg["currency"]
    rates = await fx_rates(db)
    trades = journal.all_trades(db, "paper")
    cash = cfg["start_cash"]
    missing_fx = set()
    for t in trades:
        amt = convert(t["qty"] * t["price"], t.get("currency"), cur, rates)
        fees = convert(t.get("fees") or 0, t.get("currency"), cur, rates) or 0
        if amt is None:
            missing_fx.add(t.get("currency"))
            amt = t["qty"] * t["price"]
        cash += -amt - fees if t["side"] == "buy" else amt - fees
    _, open_lots, _ = journal.match_fifo(trades)
    by_ticker: dict[str, dict] = {}
    for lot in open_lots:
        p = by_ticker.setdefault(lot["ticker"], {"ticker": lot["ticker"], "quantity": 0.0, "cost": 0.0, "currency": lot.get("currency") or "USD"})
        p["quantity"] += lot["qty"]
        p["cost"] += lot["qty"] * lot["price"]
    positions, invested_value, invested_cost = [], 0.0, 0.0
    for p in by_ticker.values():
        c = await market.chart(db, p["ticker"], "2y")
        now = c["price"] if c else None
        avg = p["cost"] / p["quantity"] if p["quantity"] else None
        value = convert(p["quantity"] * now, p["currency"], cur, rates) if now else None
        cost = convert(p["cost"], p["currency"], cur, rates) or p["cost"]
        invested_cost += cost
        invested_value += value if value is not None else cost
        positions.append({
            "ticker": p["ticker"], "quantity": round(p["quantity"], 6), "average_price": avg, "current_price": now,
            "price_currency": p["currency"], "value": round(value, 2) if value is not None else None, "cost": round(cost, 2),
            "profit_loss": round(value - cost, 2) if value is not None else None,
            "profit_loss_pct": round((value / cost - 1) * 100, 2) if (value is not None and cost) else None,
        })
    total = cash + invested_value
    record(db, "paper", total, cash, cur)
    positions.sort(key=lambda p: -(p["value"] or 0))
    return {
        "kind": "paper", "currency": cur, "start_cash": cfg["start_cash"],
        "total_value": round(total, 2), "cash": round(cash, 2),
        "invested_cost": round(invested_cost, 2), "invested_value": round(invested_value, 2),
        "unrealized_pl": round(invested_value - invested_cost, 2),
        "total_return_pct": round((total / cfg["start_cash"] - 1) * 100, 2) if cfg["start_cash"] else None,
        "positions": positions, "history": history(db, "paper"),
        "note": "Prices converted at the ECB's daily rates." + (f" No rate for {', '.join(sorted(x for x in missing_fx if x))}: used as-is." if missing_fx else ""),
    }


# ---- real (Trading 212) ----------------------------------------------------------------------------------

def _t212_headers() -> dict:
    if settings.t212_secret:
        tok = base64.b64encode(f"{settings.t212_key}:{settings.t212_secret}".encode()).decode()
        return {"Authorization": f"Basic {tok}"}
    return {"Authorization": settings.t212_key}


def t212_symbol(db, t212_ticker: str) -> str:
    """AAPL_US_EQ -> AAPL, using T212's own instrument list where possible (some tickers are legacy ids)."""
    with db.lock:
        r = db.conn.execute("SELECT symbol FROM t212 WHERE ticker=?", (t212_ticker,)).fetchone()
    return r["symbol"] if r else t212_ticker.split("_")[0]


def shape_real(db, summary: dict, positions: list[dict]) -> dict:
    cur = summary.get("currency") or "EUR"
    inv = summary.get("investments") or {}
    cash = summary.get("cash") or {}
    rows = []
    for p in positions:
        ins = p.get("instrument") or {}
        w = p.get("walletImpact") or {}
        cost, val = w.get("totalCost"), w.get("currentValue")
        rows.append({
            "ticker": t212_symbol(db, ins.get("ticker") or ""), "t212_ticker": ins.get("ticker"), "name": ins.get("name"),
            "quantity": p.get("quantity"), "average_price": p.get("averagePricePaid"), "current_price": p.get("currentPrice"),
            "price_currency": ins.get("currency"), "value": val, "cost": cost,
            "profit_loss": w.get("unrealizedProfitLoss"), "fx_impact": w.get("fxImpact"),
            "profit_loss_pct": round((val / cost - 1) * 100, 2) if (val is not None and cost) else None,
        })
    rows.sort(key=lambda r: -(r["value"] or 0))
    total = summary.get("totalValue")
    out = {
        "kind": "real", "currency": cur, "total_value": total,
        "cash": cash.get("availableToTrade"), "cash_in_pies": cash.get("inPies"), "cash_reserved": cash.get("reservedForOrders"),
        "invested_cost": inv.get("totalCost"), "invested_value": inv.get("currentValue"),
        "unrealized_pl": inv.get("unrealizedProfitLoss"), "realized_pl": inv.get("realizedProfitLoss"),
        "positions": rows,
    }
    if total is not None:
        record(db, "real", total, cash.get("availableToTrade"), cur)
    out["history"] = history(db, "real")
    return out


async def real(db) -> dict:
    if not settings.t212_key:
        return {"kind": "real", "error": "Add your Trading 212 API key to the server's .env to see your real portfolio."}
    hit = db.cache_get("t212_portfolio", 60)  # T212 allows the summary once every 5 seconds; a minute is plenty
    if hit:
        return hit
    host = "demo" if settings.t212_env == "demo" else "live"
    base = f"https://{host}.trading212.com/api/v0/equity"
    try:
        summary = (await net.get(f"{base}/account/summary", headers=_t212_headers())).json()
        positions = (await net.get(f"{base}/positions", headers=_t212_headers())).json()
    except net.HttpError as e:
        if e.status in (401, 403):
            return {"kind": "real", "error": "Your Trading 212 key can't read your account yet. In the T212 app, make a key with "
                                             "read access to account data and portfolio (leave order permissions off), then put it in the server's .env."}
        if e.status == 429:
            return {"kind": "real", "error": "Trading 212 asked us to slow down. Try again in a minute."}
        return {"kind": "real", "error": f"Trading 212 error: {e}"}
    out = shape_real(db, summary, positions if isinstance(positions, list) else positions.get("items", []))
    db.cache_put("t212_portfolio", out)
    return out


async def daily(db) -> list:
    """Log both values once an hour so the history has a point every day, even if the app isn't opened."""
    try:
        await paper(db)
    except Exception as e:
        log.info("paper portfolio: %s", e)
    if settings.t212_key:
        try:
            await real(db)
        except Exception as e:
            log.info("real portfolio: %s", e)
    return []
