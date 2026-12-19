"""Portfolio value, for paper and real trading.

Paper: a starting balance you choose (default 10,000 EUR) plus your paper trades: cash left, open
positions at today's prices, all converted to the account currency with the ECB's daily rates.
Real: read straight from Trading 212 (account summary + open positions). Read-only: needs the API key
to have the account-data and portfolio read permissions; nothing here can place orders.

Both log one value per day so the app can draw a value-over-time chart.
"""
from __future__ import annotations

import asyncio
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

FX_FEE = 0.0015  # Trading 212's currency conversion fee


def paper_settings(db) -> dict:
    s = json.loads(db.get_kv("paper_settings") or "{}")
    return {"start_cash": float(s.get("start_cash", 10000)), "currency": s.get("currency", "EUR"),
            "fx_fee": bool(s.get("fx_fee", True)), "auto_stop": bool(s.get("auto_stop", True)),
            "run": journal.paper_run(db), "started": s.get("started")}


def set_paper_settings(db, start_cash: float | None = None, currency: str | None = None, fx_fee: bool | None = None,
                       auto_stop: bool | None = None) -> dict:
    cur = json.loads(db.get_kv("paper_settings") or "{}")
    if start_cash is not None:
        cur["start_cash"] = start_cash
    if currency:
        cur["currency"] = currency.upper()
    if fx_fee is not None:
        cur["fx_fee"] = fx_fee
    if auto_stop is not None:
        cur["auto_stop"] = auto_stop
    cur.setdefault("started", dt.date.today().isoformat())
    db.set_kv("paper_settings", json.dumps(cur))
    return paper_settings(db)


def cash_moves(db) -> list[dict]:
    return json.loads(db.get_kv(f"paper_cash_moves:{journal.paper_run(db)}") or "[]")


def move_cash(db, amount: float) -> list[dict]:
    moves = cash_moves(db)
    moves.append({"day": dt.date.today().isoformat(), "amount": round(amount, 2)})
    db.set_kv(f"paper_cash_moves:{journal.paper_run(db)}", json.dumps(moves))
    return moves


def runs(db) -> list[dict]:
    return json.loads(db.get_kv("paper_runs") or "[]")


async def reset_paper(db, start_cash: float | None = None, currency: str | None = None) -> dict:
    """Archive this run (kept for comparing runs) and start again with the starting cash."""
    now = await paper(db)
    cfg = paper_settings(db)
    old = journal.paper_run(db)
    archive = runs(db)
    archive.append({"run": old, "started": cfg.get("started"), "ended": dt.date.today().isoformat(),
                    "start_cash": cfg["start_cash"], "currency": cfg["currency"], "final_value": now.get("total_value"),
                    "return_pct": now.get("total_return_pct"), "trades": now.get("stats", {}).get("trades")})
    db.set_kv("paper_runs", json.dumps(archive))
    with db.lock, db.conn:
        db.conn.execute("UPDATE portfolio_history SET kind=? WHERE kind='paper'", (f"paper#{old}",))
    db.set_kv("paper_run", str(old + 1))
    s = json.loads(db.get_kv("paper_settings") or "{}")
    s["started"] = dt.date.today().isoformat()
    if start_cash:
        s["start_cash"] = start_cash
    if currency:
        s["currency"] = currency.upper()
    db.set_kv("paper_settings", json.dumps(s))
    return await paper(db)


PRICE_BUDGET = 12.0  # seconds the paper page waits for fresh prices before using the last known ones


def _last_known_price(db, sym: str) -> float | None:
    """The newest price kept from an earlier look (live quote, then daily history), however old."""
    live = db.cache_get(f"live:{sym.upper()}", 30 * 86400)
    if live and live.get("price"):
        return live["price"]
    hist = db.cache_get(f"hist:{sym.upper()}", 365 * 86400)
    series = (hist or {}).get("series") or []
    return (hist or {}).get("price") or (series[-1][1] if series else None)


async def _prices(db, tickers: list[str], budget: float | None = None) -> dict[str, tuple[float | None, bool]]:
    """Current price of each ticker, looked up side by side. Anything not back within [budget] seconds
    uses its last known price (marked stale) and keeps loading in the background, so the next look is
    fresh: one slow or failing stock no longer holds up the whole paper account."""
    tasks = {t: asyncio.ensure_future(market.chart(db, t, "2y")) for t in tickers}
    if not tasks:
        return {}
    done, pending = await asyncio.wait(tasks.values(), timeout=PRICE_BUDGET if budget is None else budget)
    for t in pending:  # finish in the background; don't leave errors unread
        t.add_done_callback(lambda f: f.cancelled() or f.exception())
    out = {}
    for sym, task in tasks.items():
        c = None
        if task in done and not task.cancelled() and task.exception() is None:
            c = task.result()
        if c and c.get("price"):
            out[sym] = (c["price"], False)
        else:
            if task in done and not task.cancelled() and task.exception() is not None:
                log.info("paper price %s: %r", sym, task.exception())
            out[sym] = (_last_known_price(db, sym), True)
    return out


def max_drawdown(values: list[float]) -> float | None:
    peak, worst = None, 0.0
    for v in values:
        peak = v if peak is None or v > peak else peak
        if peak:
            worst = min(worst, (v / peak - 1) * 100)
    return round(worst, 2) if values else None


async def paper(db) -> dict:
    cfg = paper_settings(db)
    cur = cfg["currency"]
    rates = await fx_rates(db)
    trades = journal.all_trades(db, "paper")
    cash = cfg["start_cash"] + sum(m["amount"] for m in cash_moves(db))
    missing_fx = set()
    fx_paid = 0.0
    for t in trades:
        amt = convert(t["qty"] * t["price"], t.get("currency"), cur, rates)
        fees = convert(t.get("fees") or 0, t.get("currency"), cur, rates) or 0
        if amt is None:
            missing_fx.add(t.get("currency"))
            amt = t["qty"] * t["price"]
        if cfg["fx_fee"] and (t.get("currency") or "USD").upper() not in (cur, "GBX" if cur == "GBP" else cur):
            fees += amt * FX_FEE
            fx_paid += amt * FX_FEE
        cash += -amt - fees if t["side"] == "buy" else amt - fees
    _, open_lots, _ = journal.match_fifo(trades)
    by_ticker: dict[str, dict] = {}
    for lot in open_lots:
        p = by_ticker.setdefault(lot["ticker"], {"ticker": lot["ticker"], "quantity": 0.0, "cost": 0.0, "currency": lot.get("currency") or "USD"})
        p["quantity"] += lot["qty"]
        p["cost"] += lot["qty"] * lot["price"]
    positions, invested_value, invested_cost = [], 0.0, 0.0
    prices = await _prices(db, list(by_ticker))
    stale = sorted(t for t, (price, old) in prices.items() if old)
    for p in by_ticker.values():
        now, old = prices.get(p["ticker"], (None, True))
        avg = p["cost"] / p["quantity"] if p["quantity"] else None
        value = convert(p["quantity"] * now, p["currency"], cur, rates) if now else None
        cost = convert(p["cost"], p["currency"], cur, rates) or p["cost"]
        invested_cost += cost
        invested_value += value if value is not None else cost
        lv = journal.open_levels(trades, [l for l in open_lots if l["ticker"] == p["ticker"]])
        positions.append({
            "stop": lv["stop"], "target": lv["target"],
            "group_id": next((t.get("group_id") for t in reversed(trades) if t["ticker"] == p["ticker"] and t.get("group_id")), None),
            "ticker": p["ticker"], "quantity": round(p["quantity"], 6), "average_price": avg, "current_price": now,
            "price_currency": p["currency"], "price_stale": old, "value": round(value, 2) if value is not None else None, "cost": round(cost, 2),
            "profit_loss": round(value - cost, 2) if value is not None else None,
            "profit_loss_pct": round((value / cost - 1) * 100, 2) if (value is not None and cost) else None,
        })
    total = cash + invested_value
    record(db, "paper", total, cash, cur)
    positions.sort(key=lambda p: -(p["value"] or 0))
    closed, _, _ = journal.match_fifo(trades)
    wins = [c for c in closed if (c.get("return_pct") or 0) > 0]
    hist = history(db, "paper")
    moved = sum(m["amount"] for m in cash_moves(db))
    base = cfg["start_cash"] + moved
    return {
        "kind": "paper", "currency": cur, "start_cash": cfg["start_cash"], "cash_added": round(moved, 2),
        "settings": cfg, "runs": runs(db),
        "stats": {"trades": len(trades), "closed": len(closed), "wins": len(wins),
                  "win_rate": round(100 * len(wins) / len(closed)) if closed else None,
                  "max_drawdown_pct": max_drawdown([h["value"] for h in hist]), "fx_fees": round(fx_paid, 2)},
        "total_value": round(total, 2), "cash": round(cash, 2),
        "invested_cost": round(invested_cost, 2), "invested_value": round(invested_value, 2),
        "unrealized_pl": round(invested_value - invested_cost, 2),
        "total_return_pct": round((total / base - 1) * 100, 2) if base else None,
        "positions": positions, "history": hist,
        "note": "Prices converted at the ECB's daily rates." + (f" No rate for {', '.join(sorted(x for x in missing_fx if x))}: used as-is." if missing_fx else "")
                + (f" Last known price for {', '.join(stale)} (still loading)." if stale else ""),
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
            "price_currency": ins.get("currency"), "value": val, "cost": cost, "opened": (p.get("createdAt") or "")[:10] or None,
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
                                             "read access to account data and portfolio, then put it in the server's .env."}
        if e.status == 429:
            return {"kind": "real", "error": "Trading 212 asked us to slow down. Try again in a minute."}
        return {"kind": "real", "error": f"Trading 212 error: {e}"}
    out = shape_real(db, summary, positions if isinstance(positions, list) else positions.get("items", []))
    db.cache_put("t212_portfolio", out)
    return out


async def auto_stop(db) -> list:
    """Paper positions: sell automatically when the price reaches the stop-loss or target set on the buy."""
    if not paper_settings(db)["auto_stop"]:
        return []
    trades = journal.all_trades(db, "paper")
    from . import exits
    for sym, lots in journal.open_by_ticker(trades).items():
        qty = sum(lot["qty"] for lot in lots)
        lv = journal.open_levels(trades, lots)
        buy, stop, target = lv["buy"], lv["stop"], lv["target"]
        if not buy or qty <= 0:
            continue
        c = await market.chart(db, sym, "2y", max_age=600)
        price = c["price"] if c else None
        if not price:
            continue
        hit = "stop-loss" if stop and price <= stop else ("target" if target and price >= target else None)
        if hit:
            journal.add(db, {"ticker": sym, "side": "sell", "qty": round(qty, 6), "price": price, "currency": buy.get("currency"),
                             "traded_on": dt.date.today().isoformat(), "kind": "paper", "signal": buy.get("signal"),
                             "group_id": buy.get("group_id"), "note": f"Sold automatically at the {hit} ({price:.2f})"})
            ret = (price / (sum(lot["qty"] * lot["price"] for lot in lots) / qty) - 1) * 100
            exits.alert(db, "paper", sym, "sold", f"Sold: {sym} (paper), {ret:+.1f}%", f"Sold automatically at the {hit}, {price:.2f}.", price)
            log.info("paper auto-%s: %s at %.2f", hit, sym, price)
    return []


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
