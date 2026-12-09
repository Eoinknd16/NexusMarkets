"""Groups (Nexus's version of pies): a named basket of stocks with target weights, paper or real.

Paper groups buy straight away from paper cash. Real groups are bought as ordinary orders (one review
screen and one fingerprint for the whole group), each linked to the group, and filled orders are logged in
the journal with the group's id. Optionally a real group is also created as a Trading 212 pie (T212's pie
API is deprecated and can't move money: you fund the pie in the T212 app).

The builder makes a group from a source (insider clusters, today's picks, the top of a style, earnings beats,
analyst upgrades or your watchlist), a size, a weighting and a few limits.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import time

from . import journal, net, picks, portfolio, review, watch
from .config import settings
from .sources import market, t212

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL, kind TEXT NOT NULL, source TEXT, created_at REAL NOT NULL, started_on TEXT NOT NULL,
    targets TEXT NOT NULL, pie_id INTEGER, closed INTEGER NOT NULL DEFAULT 0, run INTEGER NOT NULL DEFAULT 1
);
"""
SOURCES = {
    "insider_clusters": "Insider clusters", "picks": "Today's picks", "earnings": "Earnings beats",
    "analyst": "Analyst upgrades", "watchlist": "My watchlist",
    "style:spec": "Top high-risk bets", "style:swing": "Top swing trades", "style:growth": "Top growth", "style:quality": "Top long-term",
}


class GroupError(Exception):
    pass


def ensure(db) -> None:
    with db.lock, db.conn:
        db.conn.executescript(SCHEMA)


# ---- builder ----------------------------------------------------------------------------------------------

def _pool_from_picks(db) -> list[dict]:
    data = json.loads(db.get_kv("picks_all") or "{}")
    best: dict[str, dict] = {}
    for st, part in (data.get("styles") or {}).items():
        for p in part.get("scored", []):
            if not p.get("ok"):
                continue
            if p["ticker"] not in best or p["score"] > best[p["ticker"]]["score"]:
                best[p["ticker"]] = {**p, "style": st}
    return list(best.values())


async def candidates(db, source: str) -> list[dict]:
    if source == "picks":
        return picks.view(db)["picks"]
    if source.startswith("style:"):
        part = (json.loads(db.get_kv("picks_all") or "{}").get("styles") or {}).get(source[6:]) or {}
        return [p for p in part.get("scored", []) if p.get("ok")]
    if source in ("earnings", "analyst"):
        tag = "earnings_beat" if source == "earnings" else "analyst_up"
        return [p for p in _pool_from_picks(db) if tag in (p.get("tags") or [])]
    if source == "insider_clusters":
        since = (dt.date.today() - dt.timedelta(days=90)).isoformat()
        rows = db.query("SELECT ticker, COUNT(DISTINCT actor) AS n FROM events WHERE source='insider' AND side='buy' AND ticker IS NOT NULL "
                        "AND COALESCE(disclosed_on, traded_on, '') >= ? GROUP BY ticker HAVING n >= 2 ORDER BY n DESC LIMIT 20", (since,))
        return await _reviewed(db, [r["ticker"] for r in rows], f"{{n}} insiders bought")
    if source == "watchlist":
        items = (await watch.listing(db)).get("items", [])
        return await _reviewed(db, [i["ticker"] for i in items[:20]], None)
    raise GroupError("Unknown source")


async def _reviewed(db, tickers: list[str], why: str | None) -> list[dict]:
    from . import company
    out = []
    for t in tickers:
        try:
            rv = await review.review(db, t)
            c = await company.company(db, t)
        except Exception as e:
            log.info("group candidate %s: %s", t, e)
            continue
        av = c.get("t212")
        if av is not None and not av.get("available"):
            continue
        out.append({"ticker": t, "name": rv.get("name"), "score": rv["score"], "price": (c.get("quote") or {}).get("price"),
                    "reasons": [w for w in rv["breakdown"] if not w.startswith("+40")][:4], "tags": rv.get("tags") or [],
                    "sector": c.get("industry"), "volatility": (c.get("price_stats") or {}).get("volatility_pct")})
    out.sort(key=lambda x: -x["score"])
    return out


def shape(cands: list[dict], n: int, weighting: str, min_score: int = 0, max_per_sector: int | None = 2) -> list[dict]:
    chosen, per_sector = [], {}
    for c in sorted(cands, key=lambda x: -x["score"]):
        if c["score"] < min_score or not c.get("price"):
            continue
        sec = c.get("sector") or "?"
        if max_per_sector and sec != "?" and per_sector.get(sec, 0) >= max_per_sector:
            continue
        per_sector[sec] = per_sector.get(sec, 0) + 1
        chosen.append(c)
        if len(chosen) >= n:
            break
    if not chosen:
        return []
    if weighting == "score":
        raw = [max(1, c["score"] - 40) for c in chosen]
    elif weighting == "risk":
        raw = [1 / max(15.0, c.get("volatility") or 40.0) for c in chosen]
    else:
        raw = [1.0] * len(chosen)
    tot = sum(raw)
    return [{**c, "weight": round(r / tot, 4)} for c, r in zip(chosen, raw)]


async def preview(db, req: dict) -> dict:
    cands = await candidates(db, req.get("source", "picks"))
    items = shape(cands, int(req.get("n", 5)), req.get("weighting", "equal"), int(req.get("min_score", 0)),
                  req.get("max_per_sector", 2))
    amount = float(req.get("amount") or 0)
    for it in items:
        it["amount"] = round(amount * it["weight"], 2)
    secs = {i.get("sector") for i in items if i.get("sector")}
    return {"source": req.get("source"), "source_label": SOURCES.get(req.get("source", ""), req.get("source")), "items": items,
            "considered": len(cands), "avg_score": round(sum(i["score"] for i in items) / len(items)) if items else None,
            "sectors": len(secs), "amount": amount}


# ---- groups ---------------------------------------------------------------------------------------------

def _row(db, gid: int) -> dict:
    with db.lock:
        r = db.conn.execute("SELECT * FROM groups WHERE id=?", (gid,)).fetchone()
    if not r:
        raise GroupError("Group not found")
    g = dict(r)
    g["targets"] = json.loads(g["targets"])
    return g


async def _prices(db, tickers) -> dict[str, float]:
    out = {}
    for t in tickers:
        c = await market.chart(db, t, "2y", max_age=600)
        if c and c.get("price"):
            out[t] = c["price"]
    return out


async def create(db, req: dict) -> dict:
    items = req["items"]
    if not items:
        raise GroupError("Pick at least one stock")
    tot = sum(i["weight"] for i in items) or 1
    targets = {i["ticker"].upper(): round(i["weight"] / tot, 4) for i in items}
    kind = req.get("kind", "paper")
    run = journal.paper_run(db) if kind == "paper" else 1  # read before taking the lock
    with db.lock, db.conn:
        gid = db.conn.execute("INSERT INTO groups(name,kind,source,created_at,started_on,targets,run) VALUES(?,?,?,?,?,?,?)",
                              (req.get("name") or "My group", kind, req.get("source"), time.time(), dt.date.today().isoformat(),
                               json.dumps(targets), run)).lastrowid
    out = {"id": gid}
    if req.get("also_pie") and kind == "real":
        out["pie"] = await make_pie(db, gid, req.get("name") or "Nexus group", targets)
    amount = float(req.get("amount") or 0)
    if amount > 0:
        out["plan"] = await plan(db, gid, "add", amount)
        if kind == "paper":
            await execute_paper(db, gid, out["plan"]["orders"])
    return out


async def make_pie(db, gid: int, name: str, targets: dict[str, float]) -> dict:
    """Creates the group as a Trading 212 pie too (deprecated API: may stop working; can't add money)."""
    shares = {}
    for t, w in targets.items():
        av = t212.availability(db, t)
        if av and av.get("available"):
            shares[av["ticker"]] = w
    tot = sum(shares.values()) or 1
    shares = {k: round(v / tot, 4) for k, v in shares.items()}
    drift = round(1 - sum(shares.values()), 4)  # T212 wants the weights to add up to exactly 1
    if shares and drift:
        k = next(iter(shares))
        shares[k] = round(shares[k] + drift, 4)
    host = "demo" if settings.t212_env == "demo" else "live"
    try:
        r = (await net.send("POST", f"https://{host}.trading212.com/api/v0/equity/pies", headers=portfolio._t212_headers(),
                            json={"name": name[:30], "icon": "Rocket", "instrumentShares": shares, "dividendCashAction": "REINVEST"})).json()
    except net.HttpError as e:
        return {"ok": False, "error": f"Trading 212 didn't create the pie: {e}"}
    pid = (r.get("settings") or {}).get("id") or r.get("id")
    with db.lock, db.conn:
        db.conn.execute("UPDATE groups SET pie_id=? WHERE id=?", (pid, gid))
    return {"ok": True, "id": pid, "note": "Pie created in Trading 212. Add money to it in the T212 app."}


async def holdings(db, g: dict) -> tuple[list[dict], list[dict]]:
    trades = journal.all_trades(db, g["kind"], include_archived=True, group_id=g["id"])
    _, open_lots, _ = journal.match_fifo(trades)
    pos: dict[str, dict] = {}
    for lot in open_lots:
        p = pos.setdefault(lot["ticker"], {"ticker": lot["ticker"], "quantity": 0.0, "cost": 0.0, "currency": lot.get("currency") or "USD"})
        p["quantity"] += lot["qty"]
        p["cost"] += lot["qty"] * lot["price"]
    return list(pos.values()), trades


async def detail(db, gid: int, with_history: bool = True) -> dict:
    g = _row(db, gid)
    pos, trades = await holdings(db, g)
    acct_cur = (portfolio.paper_settings(db)["currency"] if g["kind"] == "paper" else "EUR")
    rates = await portfolio.fx_rates(db)
    prices = await _prices(db, set(g["targets"]) | {p["ticker"] for p in pos})
    total, cost = 0.0, 0.0
    rows = []
    for p in pos:
        now = prices.get(p["ticker"])
        v = portfolio.convert(p["quantity"] * now, p["currency"], acct_cur, rates) if now else None
        c = portfolio.convert(p["cost"], p["currency"], acct_cur, rates) or p["cost"]
        total += v or c
        cost += c
        rows.append({"ticker": p["ticker"], "quantity": round(p["quantity"], 6), "value": round(v, 2) if v is not None else None,
                     "cost": round(c, 2), "profit_loss_pct": round((v / c - 1) * 100, 2) if (v and c) else None, "price": now,
                     "target_weight": g["targets"].get(p["ticker"], 0.0)})
    for r in rows:
        r["weight"] = round((r["value"] or r["cost"]) / total, 4) if total else 0
    for t, w in g["targets"].items():
        if t not in {r["ticker"] for r in rows}:
            rows.append({"ticker": t, "quantity": 0, "value": 0, "cost": 0, "profit_loss_pct": None, "price": prices.get(t),
                         "target_weight": w, "weight": 0})
    drift = round(sum(abs(r["weight"] - r["target_weight"]) for r in rows) / 2 * 100, 1)
    out = {**g, "value": round(total, 2), "cost": round(cost, 2), "currency": acct_cur,
           "return_pct": round((total / cost - 1) * 100, 2) if cost else None, "holdings": sorted(rows, key=lambda r: -(r["value"] or 0)),
           "drift_pct": drift, "source_label": SOURCES.get(g.get("source") or "", g.get("source"))}
    if with_history:
        out.update(await _history(db, g, trades))
        out["alerts"] = _alerts(db, g, trades, prices)
    return out


async def _history(db, g: dict, trades: list[dict]) -> dict:
    """Daily value of the group since it started, and SPY over the same days (both as % change)."""
    start = g["started_on"]
    series = {}
    for t in {x["ticker"] for x in trades}:
        c = await market.chart(db, t, "2y", live=False)
        if c and c.get("series"):
            series[t] = [p for p in c["series"] if p[0] >= start]
    days = sorted({d for s in series.values() for d, _ in s})
    if not days:
        return {"history": [], "spy": [], "spy_pct": None}
    pts = []
    for d in days:
        held = {}
        spent = 0.0
        for t in trades:
            if t["traded_on"] <= d:
                q = t["qty"] if t["side"] == "buy" else -t["qty"]
                held[t["ticker"]] = held.get(t["ticker"], 0) + q
                spent += t["qty"] * t["price"] * (1 if t["side"] == "buy" else -1)
        val = sum(q * (market.close_on(series.get(tk, []), d) or 0) for tk, q in held.items() if q > 0)
        if spent > 0 and val > 0:
            pts.append({"day": d, "pct": round((val / spent - 1) * 100, 2)})
    b = await market.chart(db, "SPY", "2y", live=False)
    spy = []
    if b:
        s0 = market.close_on(b["series"], start)
        spy = [{"day": d, "pct": round((v / s0 - 1) * 100, 2)} for d, v in b["series"] if d >= start and s0]
    return {"history": pts, "spy": spy, "spy_pct": spy[-1]["pct"] if spy else None}


def _alerts(db, g: dict, trades: list[dict], prices: dict) -> list[dict]:
    out = []
    for t in trades:
        if t["side"] == "buy" and t.get("stop") and prices.get(t["ticker"]):
            gap = (prices[t["ticker"]] / t["stop"] - 1) * 100
            if 0 <= gap <= 3:
                out.append({"level": "warn", "text": f"{t['ticker']} is {gap:.1f}% above its stop-loss"})
    since = (dt.date.today() - dt.timedelta(days=3)).isoformat()
    for t in g["targets"]:
        ev = db.query("SELECT title FROM events WHERE ticker=? AND COALESCE(disclosed_on, traded_on, '') >= ? LIMIT 1", (t, since))
        if ev:
            out.append({"level": "info", "text": f"New: {ev[0]['title']}"})
    return out[:6]


async def listing(db) -> list[dict]:
    with db.lock:
        rows = [dict(r) for r in db.conn.execute("SELECT id FROM groups WHERE closed=0 ORDER BY created_at DESC").fetchall()]
    out = []
    for r in rows:
        try:
            d = await detail(db, r["id"])
        except Exception as e:
            log.info("group %s: %s", r["id"], e)
            continue
        if d["kind"] == "paper" and d["run"] != journal.paper_run(db):
            continue  # from an earlier (reset) paper run
        out.append({k: d[k] for k in ("id", "name", "kind", "source_label", "started_on", "value", "return_pct", "spy_pct", "pie_id", "currency")}
                   | {"count": len(d["targets"]), "spark": [p["pct"] for p in d["history"]][-40:],
                      "colors": list(d["targets"].keys())})
    return out


async def plan(db, gid: int, action: str, amount: float = 0.0) -> dict:
    """Orders for: add (spread money by target weights), rebalance (back to targets), sell_all."""
    g = _row(db, gid)
    d = await detail(db, gid, with_history=False)
    rates = await portfolio.fx_rates(db)
    orders = []
    for h in d["holdings"]:
        price = h["price"]
        if not price:
            continue
        cur = (t212.availability(db, h["ticker"]) or {}).get("currency") or "USD"
        p_acct = portfolio.convert(price, cur, d["currency"], rates) or price
        if action == "sell_all":
            if h["quantity"] > 0:
                orders.append({"ticker": h["ticker"], "side": "sell", "shares": h["quantity"], "amount": round(h["quantity"] * p_acct, 2), "price": price})
            continue
        if action == "add":
            want = amount * h["target_weight"]
        else:  # rebalance
            want = d["value"] * h["target_weight"] - (h["value"] or 0)
        if abs(want) < 1:
            continue
        side = "buy" if want > 0 else "sell"
        shares = abs(want) / p_acct
        if side == "sell":
            shares = min(shares, h["quantity"])
        orders.append({"ticker": h["ticker"], "side": side, "shares": round(shares, 4), "amount": round(abs(want), 2), "price": price,
                       "currency": cur})
    return {"group_id": gid, "kind": g["kind"], "action": action, "orders": orders, "currency": d["currency"]}


async def execute_paper(db, gid: int, orders: list[dict]) -> dict:
    g = _row(db, gid)
    if g["kind"] != "paper":
        raise GroupError("Real groups go through the order review screen")
    p = await portfolio.paper(db)
    need = sum(o["amount"] for o in orders if o["side"] == "buy") - sum(o["amount"] for o in orders if o["side"] == "sell")
    if need > (p.get("cash") or 0) + 0.01:
        raise GroupError(f"Not enough paper cash: {need:,.2f} needed, {p.get('cash', 0):,.2f} available. Add cash in Paper account.")
    today = dt.date.today().isoformat()
    for o in sorted(orders, key=lambda o: o["side"] != "sell"):  # sells first
        if o["shares"] <= 0:
            continue
        journal.add(db, {"ticker": o["ticker"], "side": o["side"], "qty": o["shares"], "price": o["price"], "currency": o.get("currency") or "USD",
                         "traded_on": today, "kind": "paper", "group_id": gid, "note": f"Group: {g['name']}"})
    return {"ok": True, "done": len(orders)}


def update(db, gid: int, name: str | None, targets: dict[str, float] | None) -> dict:
    g = _row(db, gid)
    t = g["targets"]
    if targets:
        tot = sum(targets.values()) or 1
        t = {k.upper(): round(v / tot, 4) for k, v in targets.items() if v > 0}
    with db.lock, db.conn:
        db.conn.execute("UPDATE groups SET name=?, targets=? WHERE id=?", (name or g["name"], json.dumps(t), gid))
    return _row(db, gid)


def close(db, gid: int) -> None:
    with db.lock, db.conn:
        db.conn.execute("UPDATE groups SET closed=1 WHERE id=?", (gid,))
