"""Placing orders on Trading 212 from the app.

Two steps, so nothing is sent by accident:
  1. preview(): checks the order and works out the share count and cost. Returns a preview id that lasts 2 minutes.
  2. confirm(preview_id): sends that exact order to T212, once. A preview id can't be used twice, because
     T212's order calls aren't idempotent and a resend would buy twice.

The phone asks for your fingerprint or PIN between the two steps. Orders stay off on the server until
TRADING_ENABLED=true is set in .env, and MAX_ORDER_VALUE (optional) caps each order.

A buy with a stop-loss places the stop as a separate sell-stop order once T212 says the buy has filled
(market orders placed while the market is shut wait for the open). The follow() job does this and also
logs each filled order in the journal as a real trade.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import math
import secrets
import time

from . import journal, net, portfolio, risk
from .config import settings
from .sources import market, t212

log = logging.getLogger(__name__)

PREVIEW_TTL = 120
TYPES = ("market", "limit", "stop")

SCHEMA = """
CREATE TABLE IF NOT EXISTS order_previews (
    id TEXT PRIMARY KEY, body TEXT NOT NULL, created_at REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    t212_id INTEGER, ticker TEXT NOT NULL, t212_ticker TEXT NOT NULL, side TEXT NOT NULL, type TEXT NOT NULL,
    quantity REAL NOT NULL, limit_price REAL, stop_price REAL, stop_loss REAL, currency TEXT,
    status TEXT NOT NULL, fill_price REAL, filled_quantity REAL, error TEXT,
    stop_order_id INTEGER, journal_id INTEGER, created_at REAL NOT NULL, done INTEGER NOT NULL DEFAULT 0
);
"""


class OrderError(Exception):
    """Something the user should read: shown as-is in the app."""


def ensure(db) -> None:
    with db.lock, db.conn:
        db.conn.executescript(SCHEMA)
        cols = [r[1] for r in db.conn.execute("PRAGMA table_info(orders)").fetchall()]
        if "group_id" not in cols:
            db.conn.execute("ALTER TABLE orders ADD COLUMN group_id INTEGER")


def _base() -> str:
    host = "demo" if settings.t212_env == "demo" else "live"
    return f"https://{host}.trading212.com/api/v0/equity"


def floor_qty(q: float, places: int = 3) -> float:
    f = 10 ** places
    return math.floor(q * f + 1e-9) / f


def status() -> dict:
    return {"enabled": settings.trading_enabled and bool(settings.t212_key),
            "has_key": bool(settings.t212_key), "trading_switch": settings.trading_enabled,
            "env": settings.t212_env, "max_order_value": settings.max_order_value or None}


async def _price(db, sym: str) -> float | None:
    q = await market._live(db, sym)
    if q and q.get("price"):
        return float(q["price"])
    c = await market.chart(db, sym, max_age=600)
    return float(c["price"]) if c and c.get("price") else None


async def _account(db) -> dict:
    """Account currency, cash and positions (keyed by T212 ticker). Uses the portfolio cache when fresh."""
    real = await portfolio.real(db)
    if real.get("error"):
        raise OrderError(real["error"])
    held = {p["t212_ticker"]: p.get("quantity") or 0 for p in real.get("positions", [])}
    return {"currency": real.get("currency") or "EUR", "cash": real.get("cash"), "held": held}


async def preview(db, req: dict) -> dict:
    if not settings.t212_key:
        raise OrderError("Add your Trading 212 API key to the server's .env first.")
    if not settings.trading_enabled:
        raise OrderError("Trading is switched off on the server. Set TRADING_ENABLED=true in .env and restart it.")
    sym = (req.get("ticker") or "").upper().strip()
    side = req.get("side")
    typ = req.get("type", "market")
    if side not in ("buy", "sell") or typ not in TYPES or not sym:
        raise OrderError("That order isn't complete.")
    av = t212.availability(db, sym)
    if not av or not av.get("available"):
        raise OrderError(f"{sym} isn't available on Trading 212.")
    price = await _price(db, sym)
    if not price:
        raise OrderError(f"Couldn't get a live price for {sym}. Try again in a minute.")
    acct = await _account(db)
    rates = await portfolio.fx_rates(db)
    inst_cur = (av.get("currency") or "USD").upper()

    amount = float(req.get("amount") or 0)
    if amount <= 0:
        raise OrderError("Enter an amount above zero.")
    ref_price = {"limit": req.get("limit_price"), "stop": req.get("stop_price")}.get(typ) or price
    ref_price = float(ref_price)
    if ref_price <= 0:
        raise OrderError("The price needs to be above zero.")
    if req.get("amount_kind") == "shares":
        qty = floor_qty(amount)
    else:  # amount in account currency
        inst_amount = portfolio.convert(amount, acct["currency"], inst_cur, rates)
        if inst_amount is None:
            raise OrderError(f"No exchange rate for {inst_cur}; enter the amount in shares instead.")
        qty = floor_qty(inst_amount / ref_price)
    if qty <= 0:
        raise OrderError("That's less than the smallest amount T212 will trade.")

    est_inst = qty * ref_price
    est_acct = portfolio.convert(est_inst, inst_cur, acct["currency"], rates)
    warnings = []
    if side == "buy":
        if acct["cash"] is not None and est_acct is not None and est_acct > acct["cash"] * 1.0:
            raise OrderError(f"Not enough cash: about {est_acct:,.2f} {acct['currency']} needed, {acct['cash']:,.2f} available.")
    else:
        held = acct["held"].get(av["ticker"], 0)
        if held <= 0:
            raise OrderError(f"You don't hold any {sym}.")
        if qty > held:
            qty = floor_qty(held)
            est_inst = qty * ref_price
            est_acct = portfolio.convert(est_inst, inst_cur, acct["currency"], rates)
            warnings.append(f"You hold {held:g} shares, so this sells all of them.")
    limit = risk.settings(db)["max_order"]
    if limit and est_acct and est_acct > limit:
        raise OrderError(f"That's over your limit of {limit:,.0f} {acct['currency']} per order (Risk rules).")

    stop_loss = req.get("stop_loss")
    if stop_loss is not None:
        stop_loss = float(stop_loss)
        if side != "buy" or not (0 < stop_loss < ref_price):
            raise OrderError("The stop-loss has to be below the buy price.")
    if typ == "limit":
        lp = float(req.get("limit_price") or 0)
        if side == "buy" and lp > price * 1.02:
            warnings.append("Your limit is above today's price, so it will likely fill straight away.")
    if typ == "market" and not _us_market_open():
        warnings.append("The US market is closed, so this fills at the price when it opens, which can be different.")
    for w in req.get("things_to_know") or []:
        if isinstance(w, str) and len(warnings) < 5:
            warnings.append(w[:200])

    body = {
        "ticker": sym, "t212_ticker": av["ticker"], "name": av.get("name"), "side": side, "type": typ,
        "quantity": qty, "price": round(price, 4), "limit_price": req.get("limit_price"), "stop_price": req.get("stop_price"),
        "time_validity": "GOOD_TILL_CANCEL" if req.get("good_till_cancel") else "DAY",
        "stop_loss": stop_loss, "currency": inst_cur, "est_value": round(est_inst, 2),
        "account_currency": acct["currency"], "est_value_account": round(est_acct, 2) if est_acct is not None else None,
        "cash": acct["cash"], "env": settings.t212_env, "warnings": warnings, "group_id": req.get("group_id"),
    }
    if stop_loss and est_acct:
        body["max_loss_account"] = round(est_acct * (1 - stop_loss / ref_price), 2)
    pid = secrets.token_urlsafe(16)
    with db.lock, db.conn:
        db.conn.execute("DELETE FROM order_previews WHERE created_at < ?", (time.time() - 3600,))
        db.conn.execute("INSERT INTO order_previews(id,body,created_at) VALUES(?,?,?)", (pid, json.dumps(body), time.time()))
    return {"preview_id": pid, "expires_in": PREVIEW_TTL, **body}


def _us_market_open(now: dt.datetime | None = None) -> bool:
    now = now or dt.datetime.now(dt.timezone.utc)
    if now.weekday() >= 5:
        return False
    m = now.hour * 60 + now.minute
    return 14 * 60 + 30 <= m < 21 * 60  # 9:30–16:00 New York, close enough across daylight-saving changes


def take_preview(db, pid: str) -> dict:
    with db.lock, db.conn:
        row = db.conn.execute("SELECT * FROM order_previews WHERE id=?", (pid,)).fetchone()
        if not row:
            raise OrderError("That order review wasn't found. Start the order again.")
        if row["used"]:
            raise OrderError("That order was already sent.")
        if time.time() - row["created_at"] > PREVIEW_TTL:
            raise OrderError("The review expired (prices move). Review the order again.")
        db.conn.execute("UPDATE order_previews SET used=1 WHERE id=?", (pid,))
    return json.loads(row["body"])


def t212_payload(b: dict) -> tuple[str, dict]:
    qty = b["quantity"] if b["side"] == "buy" else -b["quantity"]
    if b["type"] == "market":
        return "market", {"ticker": b["t212_ticker"], "quantity": qty}
    if b["type"] == "limit":
        return "limit", {"ticker": b["t212_ticker"], "quantity": qty, "limitPrice": float(b["limit_price"]),
                         "timeValidity": b["time_validity"]}
    return "stop", {"ticker": b["t212_ticker"], "quantity": qty, "stopPrice": float(b["stop_price"]),
                    "timeValidity": b["time_validity"]}


async def confirm(db, pid: str) -> dict:
    if not settings.trading_enabled:
        raise OrderError("Trading is switched off on the server.")
    b = take_preview(db, pid)
    kind, payload = t212_payload(b)
    try:
        r = (await net.send("POST", f"{_base()}/orders/{kind}", headers=portfolio._t212_headers(), json=payload)).json()
    except net.HttpError as e:
        msg = str(e).split(": ", 1)[-1] if ": " in str(e) else str(e)
        if e.status in (401, 403):
            msg = "Your T212 key isn't allowed to place orders. Give it order-execute permission in the T212 app."
        elif e.status == 429:
            msg = "Trading 212 asked us to slow down. Wait a few seconds and try again."
        _log_order(db, b, None, "REJECTED", error=msg, done=1)
        raise OrderError(f"Trading 212 didn't accept the order: {msg}")
    oid = _log_order(db, b, r.get("id"), r.get("status") or "NEW")
    db.cache_put("t212_pending", None)
    db.cache_put("t212_portfolio", {})  # make the next portfolio read fresh
    return {"order_id": oid, "t212_id": r.get("id"), "status": r.get("status"), "ticker": b["ticker"],
            "side": b["side"], "quantity": b["quantity"], "stop_loss": b.get("stop_loss")}


def _log_order(db, b: dict, t212_id, status_: str, error: str | None = None, done: int = 0) -> int:
    with db.lock, db.conn:
        cur = db.conn.execute(
            "INSERT INTO orders(t212_id,ticker,t212_ticker,side,type,quantity,limit_price,stop_price,stop_loss,currency,status,error,created_at,done,group_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (t212_id, b["ticker"], b["t212_ticker"], b["side"], b["type"], b["quantity"], b.get("limit_price"), b.get("stop_price"),
             b.get("stop_loss"), b.get("currency"), status_, error, time.time(), done, b.get("group_id")))
        return cur.lastrowid


def recent(db, limit: int = 30) -> list[dict]:
    with db.lock:
        return [dict(r) for r in db.conn.execute("SELECT * FROM orders ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]


async def pending(db) -> list[dict]:
    """Open orders on Trading 212, including ones placed in the T212 app. T212 allows this call once every
    5 seconds, so it's cached briefly; if T212 says slow down, the last list is shown."""
    if not settings.t212_key:
        return []
    hit = db.cache_get("t212_pending", 15)
    if hit is not None:
        return hit
    try:
        r = (await net.get(f"{_base()}/orders", headers=portfolio._t212_headers())).json()
    except net.HttpError as e:
        last = db.cache_get("t212_pending", 3600)
        if e.status == 429 and last is not None:
            return last
        if e.status in (401, 403):
            raise OrderError("Your Trading 212 key can't read orders. In the T212 app, give the key the 'Orders: read' permission.")
        raise OrderError(f"Trading 212 didn't return your orders ({e.status}). Try again in a few seconds.")
    items = r if isinstance(r, list) else r.get("items", [])
    out = [{"t212_id": o.get("id"), "ticker": portfolio.t212_symbol(db, o.get("ticker") or ""), "type": o.get("type"),
             "side": o.get("side") or ("BUY" if (o.get("quantity") or 0) > 0 else "SELL"), "quantity": o.get("quantity"),
             "limit_price": o.get("limitPrice"), "stop_price": o.get("stopPrice"), "status": o.get("status"),
             "created_at": o.get("createdAt") or o.get("creationTime"), "filled_quantity": o.get("filledQuantity"),
             "value": o.get("value")} for o in items]
    db.cache_put("t212_pending", out)
    return out


async def cancel(db, t212_id: int) -> None:
    if not settings.trading_enabled:
        raise OrderError("Trading is switched off on the server.")
    try:
        await net.send("DELETE", f"{_base()}/orders/{int(t212_id)}", headers=portfolio._t212_headers())
    except net.HttpError as e:
        raise OrderError(f"Couldn't cancel: {e}")
    with db.lock, db.conn:
        db.conn.execute("UPDATE orders SET status='CANCELLED', done=1 WHERE t212_id=? AND done=0", (t212_id,))
    db.cache_put("t212_pending", None)


# ---- follow-up job: fills, journal, stop-losses -------------------------------------------------------

def fill_from_history(items: list[dict], t212_id: int) -> dict | None:
    for o in items:
        order = o.get("order") or o
        if order.get("id") != t212_id:
            continue
        fill = o.get("fill") or {}
        return {"status": order.get("status"),
                "fill_price": fill.get("price") or order.get("fillPrice") or order.get("filledPrice"),
                "filled_quantity": abs(fill.get("quantity") or order.get("filledQuantity") or 0) or None}
    return None


async def follow(db) -> list:
    """Every 2 minutes: check orders still open. When one fills, log it and place its stop-loss."""
    if not settings.t212_key:
        return []
    with db.lock:
        rows = [dict(r) for r in db.conn.execute(
            "SELECT * FROM orders WHERE done=0 AND t212_id IS NOT NULL AND created_at > ?", (time.time() - 30 * 86400,)).fetchall()]
    h = portfolio._t212_headers()
    for o in rows:
        try:
            await net.get(f"{_base()}/orders/{o['t212_id']}", headers=h)
            continue  # still pending
        except net.HttpError as e:
            if e.status != 404:
                log.info("order %s: %s", o["t212_id"], e)
                continue
        try:
            hist = (await net.get(f"{_base()}/history/orders", headers=h,
                                  params={"ticker": o["t212_ticker"], "limit": 20})).json()
        except net.HttpError as e:
            log.info("order history %s: %s", o["ticker"], e)
            continue
        f = fill_from_history(hist.get("items", []) if isinstance(hist, dict) else hist, o["t212_id"])
        if not f:
            continue
        upd = {"status": f["status"] or "FILLED", "fill_price": f["fill_price"], "filled_quantity": f["filled_quantity"], "done": 1}
        if (f["status"] or "FILLED") == "FILLED" and f["fill_price"] and f["filled_quantity"]:
            upd["journal_id"] = journal.add(db, {
                "ticker": o["ticker"], "side": o["side"], "qty": f["filled_quantity"], "price": f["fill_price"],
                "currency": o["currency"], "traded_on": dt.date.today().isoformat(), "kind": "real",
                "group_id": o.get("group_id"), "stop": o.get("stop_loss"),
                "note": f"Placed from Nexus (T212 order {o['t212_id']})"})
            if o["side"] == "buy" and o["stop_loss"]:
                try:
                    s = (await net.send("POST", f"{_base()}/orders/stop", headers=h, json={
                        "ticker": o["t212_ticker"], "quantity": -floor_qty(f["filled_quantity"]),
                        "stopPrice": o["stop_loss"], "timeValidity": "GOOD_TILL_CANCEL"})).json()
                    upd["stop_order_id"] = s.get("id")
                except net.HttpError as e:
                    upd["error"] = f"Bought, but the stop-loss wasn't accepted: {e}"
        sets = ", ".join(f"{k}=?" for k in upd)
        with db.lock, db.conn:
            db.conn.execute(f"UPDATE orders SET {sets} WHERE id=?", (*upd.values(), o["id"]))
    return []


# ---- several orders at once (groups) ---------------------------------------------------------------------

async def preview_batch(db, items: list[dict], group_id: int | None = None) -> dict:
    """Checks every order of a group; one review screen and one fingerprint for all of them."""
    previews, errors = [], []
    for it in items:
        try:
            previews.append(await preview(db, {**it, "group_id": group_id}))
        except OrderError as e:
            errors.append({"ticker": it.get("ticker"), "error": str(e)})
    buys = sum(p["est_value_account"] or 0 for p in previews if p["side"] == "buy")
    sells = sum(p["est_value_account"] or 0 for p in previews if p["side"] == "sell")
    cash = previews[0]["cash"] if previews else None
    warnings = []
    if cash is not None and buys - sells > cash:
        warnings.append(f"Together these buys need about {buys - sells:,.0f}, more than the {cash:,.0f} cash available: some may be rejected.")
    bid = secrets.token_urlsafe(12)
    db.set_kv(f"order_batch:{bid}", json.dumps({"ids": [p["preview_id"] for p in previews], "at": time.time()}))
    return {"batch_id": bid, "previews": previews, "errors": errors, "buy_total": round(buys, 2), "sell_total": round(sells, 2),
            "currency": previews[0]["account_currency"] if previews else None, "warnings": warnings, "expires_in": PREVIEW_TTL}


async def confirm_batch(db, batch_id: str) -> dict:
    raw = db.get_kv(f"order_batch:{batch_id}")
    if not raw:
        raise OrderError("That group order wasn't found. Review it again.")
    db.set_kv(f"order_batch:{batch_id}", "")
    results = []
    for pid in json.loads(raw)["ids"]:
        try:
            results.append({"ok": True, **(await confirm(db, pid))})
        except OrderError as e:
            results.append({"ok": False, "error": str(e)})
    return {"results": results, "sent": sum(1 for r in results if r["ok"]), "failed": sum(1 for r in results if not r["ok"])}
