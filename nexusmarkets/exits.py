"""When to sell: checks every stock you hold (paper and Trading 212) and says when a trade looks finished.

Each position is judged by the kind of trade it is (high-risk bet, swing, growth, long-term). Every rule that
applies adds weight, and every one is shown with the result:
  100+       time to sell, or take profit if you're up
  50 to 99   getting close
  under 50   hold
One clear trigger is enough on its own (stop or target reached, profit slipping away, time up, serious filing).
Softer signs (weak trend, falling Nexus score, results days away) only add up to a sell together.

Runs every 15 minutes. Rules of thumb for judging a trade, not advice, and nothing here sells anything.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import statistics
import time

from . import company, journal, net, picks, portfolio, review, risk, screen
from .config import settings
from .sources import market

log = logging.getLogger(__name__)

# trail_from: once a trade has been up this much, a fall of `trail` % from its high ends it.
# days: how long this kind of trade gets to work. ma: the average that shows its trend.
RULES = {
    "spec": {"trail_from": 25, "trail": 20, "days": 21, "ma": 20, "stretch": 60},
    "swing": {"trail_from": 8, "trail": 8, "days": 56, "ma": 50, "stretch": 25},
    "growth": {"trail_from": 20, "trail": 15, "days": 270, "ma": 200, "stretch": None},
    "quality": {"trail_from": None, "trail": None, "days": None, "ma": 200, "stretch": None},
}
SHORT = {"spec": "high-risk bet", "swing": "swing trade", "growth": "growth trade", "quality": "long-term hold"}
LABELS = {"sell": "Time to sell", "profit": "Take profit", "watch": "Getting close", "hold": "Hold", "unknown": "Can't check"}
SELL, WATCH = 100, 50
REMIND = 3 * 86400  # the same reason isn't alerted again for 3 days
KEEP = 7 * 86400    # "Keep holding" quiets the current reasons for a week

SCHEMA = """
CREATE TABLE IF NOT EXISTS exit_state (
    kind        TEXT NOT NULL,   -- paper | real
    ticker      TEXT NOT NULL,
    style       TEXT NOT NULL,
    style_from  TEXT NOT NULL,   -- pick | default | you
    stop        REAL,            -- your own level: NULL = automatic, 0 = off
    target      REAL,
    first_seen  TEXT NOT NULL,
    first_score INTEGER,
    alerted     TEXT NOT NULL DEFAULT '{}',   -- reason code -> when it was last alerted
    kept        TEXT NOT NULL DEFAULT '[]',   -- reason codes you chose to hold through
    kept_until  REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (kind, ticker)
);
CREATE TABLE IF NOT EXISTS exit_alerts (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    kind    TEXT NOT NULL,
    ticker  TEXT NOT NULL,
    at      REAL NOT NULL,
    action  TEXT NOT NULL,       -- sell | profit | watch | sold
    title   TEXT NOT NULL,
    text    TEXT NOT NULL,
    price   REAL
);
CREATE INDEX IF NOT EXISTS ix_exit_alerts_at ON exit_alerts(at);
"""


class ExitError(Exception):
    pass


def ensure(db) -> None:
    with db.lock, db.conn:
        db.conn.executescript(SCHEMA)


def _exec(db, sql: str, args: tuple = ()) -> int:
    with db.lock, db.conn:
        return db.conn.execute(sql, args).rowcount


# ---- the rules ----------------------------------------------------------------------------------------

def rsi(closes: list[float], n: int = 14) -> float | None:
    """Relative strength index (0-100). Over 80 means an unusually hot run."""
    if len(closes) < n + 1:
        return None
    moves = [b - a for a, b in zip(closes[-(n * 5 + 1):], closes[-(n * 5 + 1):][1:])]
    up = statistics.mean(max(m, 0) for m in moves[:n])
    down = statistics.mean(max(-m, 0) for m in moves[:n])
    for m in moves[n:]:
        up, down = (up * (n - 1) + max(m, 0)) / n, (down * (n - 1) + max(-m, 0)) / n
    if not down:
        return 100.0 if up else 50.0
    return 100 - 100 / (1 + up / down)


def _p(v: float) -> str:
    return f"{v:,.2f}" if v >= 1 else f"{v:.4f}"


def judge(f: dict, today: dt.date | None = None) -> dict:
    """The verdict on one position. `f` holds what's known about it; anything missing skips its rule."""
    today = today or dt.date.today()
    style, price, entry = f["style"], f.get("price"), f.get("entry")
    r = RULES[style]
    if not price or not entry:
        return {"action": "unknown", "label": LABELS["unknown"], "weight": 0, "return_pct": None, "peak_pct": None, "days": None,
                "reasons": [{"code": "no_price", "weight": 0, "text": "No price for this stock right now, so it wasn't checked"}]}
    out: list[dict] = []

    def add(code: str, weight: int, text: str) -> None:
        out.append({"code": code, "weight": weight, "text": text})

    ret = (price / entry - 1) * 100
    stop, target, opened = f.get("stop"), f.get("target"), f.get("opened")
    days = (today - dt.date.fromisoformat(opened)).days if opened else None
    series = f.get("series") or []
    closes = [c for _, c in series]
    since = [c for d, c in series if opened and d >= opened]
    peak = max(since + [price])
    peak_pct = (peak / entry - 1) * 100
    toward = ret / ((target / entry - 1) * 100) if target and target > entry else None  # 1.0 = at the target

    if f.get("mismatch"):
        add("mismatch", WATCH, "Its price history doesn't match your buy price (a stock split, maybe). Check it yourself")

    # Clear triggers.
    if stop and price <= stop:
        add("stop", 100, f"At {_p(price)} it's reached the stop at {_p(stop)}")
    elif stop and ret < 0 and price <= stop * 1.02:
        add("near_stop", 35, f"Within 2% of the stop at {_p(stop)}")
    if target and price >= target:
        add("target", 100, f"Reached the target of {_p(target)}")
    fell = (1 - price / peak) * 100
    if r["trail"] and peak_pct >= r["trail_from"] and fell >= r["trail"]:
        add("trail", 100, f"Was up {peak_pct:.0f}% at its best and has dropped {fell:.0f}% from there: the run looks over")
    elif style == "quality" and fell >= 30:
        add("deep_fall", 50, f"Down {fell:.0f}% from its high since you bought")
    if r["days"] and days is not None:
        if days >= r["days"] and (ret < r["trail_from"] if toward is None else toward < 0.5):
            add("time", 100, f"Held {days} days, past the {r['days']} a {SHORT[style]} usually gets, without getting far")
        elif days >= r["days"]:
            add("time_soft", 40, f"Held {days} days, past the {r['days']} a {SHORT[style]} usually gets")
        elif style in ("spec", "swing") and days >= r["days"] / 2 and abs(ret) < 3:
            add("flat", 25, f"Hardly moved in {days} days: the money may do better elsewhere")
    bad = [x for x in f.get("filings") or [] if x.get("level") == "warn" and opened and x["filed"] >= opened]
    if bad:
        add("filing", 100, f"Serious company filing since you bought: {bad[0]['what']} ({bad[0]['filed']})")

    # Softer signs.
    n = r["ma"]
    if len(closes) >= n:
        ma = statistics.mean(closes[-n:])
        if price < ma:
            add("trend", 30, f"Below its {n}-day average: the trend has turned down")
        elif r["stretch"] and ret > 0 and (price / ma - 1) * 100 >= r["stretch"]:
            add("stretched", 40, f"{(price / ma - 1) * 100:.0f}% above its {n}-day average: runs this stretched often pull back")
    hot = rsi(closes) if style in ("spec", "swing") else None
    if hot is not None and hot >= 80 and ret > 0:
        add("hot", 30, f"Very hot run (RSI {hot:.0f}): often a good moment to sell into")
    if f.get("day_pct") is not None and f["day_pct"] <= (-20 if style == "spec" else -10):
        add("drop", 40, f"Down {-f['day_pct']:.0f}% today: check the headlines")
    score, first = f.get("score"), f.get("first_score")
    if score is not None and score < 40:
        add("score", 40, f"Nexus score is down to {score}: more red flags than reasons to hold")
    elif score is not None and first is not None and first - score >= 15:
        add("score", 30, f"Nexus score has fallen from {first} to {score}")
    e = f.get("earnings") or {}
    if e.get("date") and style in ("swing", "spec"):
        left = (dt.date.fromisoformat(e["date"]) - today).days
        if 0 <= left <= 3:
            when = "today" if left == 0 else "tomorrow" if left == 1 else f"in {left} days"
            est = "" if e.get("confirmed") else " (estimated date)"
            add("results", 40 if style == "swing" else 20, f"Results due {when}{est}: the price can jump past your stop")
    if (f.get("insider_sellers") or 0) >= 2:
        add("insiders", 25, f"{f['insider_sellers']} insiders have sold since you bought")
    if f.get("fund_exit"):
        add("fund", 20, f"{f['fund_exit']} sold out since you bought")
    if f.get("market_down") and style != "quality":
        add("market", 15, "The S&P 500 is below its 200-day average")

    out.sort(key=lambda x: -x["weight"])
    total = sum(x["weight"] for x in out)
    bad_exit = any(x["code"] == "filing" for x in out)
    action = ("profit" if ret > 2 and not bad_exit else "sell") if total >= SELL else "watch" if total >= WATCH else "hold"
    return {"action": action, "label": LABELS[action], "weight": total, "reasons": out, "return_pct": round(ret, 2),
            "peak_pct": round(peak_pct, 2), "days": days}


# ---- what's known about each position --------------------------------------------------------------------

def _state(db, kind: str, sym: str) -> dict | None:
    rows = db.query("SELECT * FROM exit_state WHERE kind=? AND ticker=?", (kind, sym))
    return rows[0] if rows else None


def _guess_style(db, sym: str, opened: str) -> tuple[str, str, int | None]:
    """The style it was picked under shortly before you bought it, else your current picks style."""
    now = picks.style(db)
    from_day = (dt.date.fromisoformat(opened) - dt.timedelta(days=7)).isoformat()
    rows = db.query("SELECT style, score FROM pick_log WHERE ticker=? AND day BETWEEN ? AND ? ORDER BY day DESC, score DESC", (sym, from_day, opened))
    row = next((x for x in rows if x["style"] == now), rows[0] if rows else None)
    return (row["style"], "pick", row["score"]) if row and row["style"] in RULES else (now, "default", None)


def _ensure_state(db, kind: str, sym: str, opened: str | None) -> dict:
    s = _state(db, kind, sym)
    if not s:
        today = dt.date.today().isoformat()
        st, src, score = _guess_style(db, sym, opened or today)
        _exec(db, "INSERT OR IGNORE INTO exit_state(kind,ticker,style,style_from,first_seen,first_score) VALUES(?,?,?,?,?,?)",
              (kind, sym, st, src, opened or today, score))
        s = _state(db, kind, sym)
    return s


def _levels(own: float | None, bought: float | None, auto: float | None, bought_from: str) -> tuple[float | None, str]:
    """Which stop/target counts: the one you set here, the one on the trade, or the style's usual one."""
    if own is not None:
        return (own or None), "you"
    if bought:
        return bought, bought_from
    return auto, "auto"


async def _facts(db, p: dict, deep: bool) -> tuple[dict, dict]:
    kind, sym = p["kind"], p["ticker"]
    s = _ensure_state(db, kind, sym, p.get("opened"))
    style, opened = s["style"], p.get("opened") or s["first_seen"]
    try:
        c = await market.chart(db, sym, "2y")
    except Exception as e:
        log.info("exit chart %s: %r", sym, e)
        c = None
    price, entry = p.get("current_price"), p.get("average_price")
    mismatch, us = False, True
    if kind == "real":
        # T212's own price decides. A chart that disagrees belongs to another listing with the same ticker: don't use it.
        if c and price and c.get("price") and not 0.85 <= c["price"] / price <= 1.15:
            c = None
        if (p.get("price_currency") or "USD").upper() != "USD":
            c = None
        us = c is not None  # no matching US chart: judge it on price, stop, target and time only
    else:
        price = (c or {}).get("price") or price
        then = market.close_on((c or {}).get("series") or [], opened)
        if then and p.get("first_price") and not 0.6 <= then / p["first_price"] <= 1.6:
            mismatch = True
    info, score = {}, None
    if us:
        info = db.cache_get(f"company:{sym}", 30 * 86400) or {}
        rv = review.cached(db, sym, style)
        if deep:
            try:
                info = await company.company(db, sym)
                rv = rv or await review.review(db, sym, style)
            except Exception as e:
                log.info("exit review %s: %r", sym, e)
        score = rv["score"] if rv else None
        if score is not None and s["first_score"] is None:
            _exec(db, "UPDATE exit_state SET first_score=? WHERE kind=? AND ticker=?", (score, kind, sym))
            s["first_score"] = score
    plan = picks.plan(style, entry, (info.get("price_stats") or {}).get("beta")) or {}
    stop, stop_from = _levels(s["stop"], p.get("stop"), plan.get("stop"), p.get("stop_from") or "trade")
    target, target_from = _levels(s["target"], p.get("target"), plan.get("target"), "trade")
    ev = db.query("SELECT source, side, actor FROM events WHERE ticker=? AND side IN ('sell','exit') "
                  "AND COALESCE(disclosed_on, traded_on, '') >= ?", (sym, opened)) if us else []
    prev = (c or {}).get("prev_close")
    facts = {
        "style": style, "price": price, "entry": entry, "opened": opened, "stop": stop, "target": target, "mismatch": mismatch,
        "series": [] if (not c or c.get("quote_only") or mismatch) else c["series"],
        "day_pct": (price / prev - 1) * 100 if (price and prev) else None,
        "score": score, "first_score": s["first_score"], "filings": info.get("filings"), "earnings": info.get("earnings"),
        "insider_sellers": len({e["actor"] for e in ev if e["source"] == "insider"}),
        "fund_exit": next((e["actor"] for e in ev if e["source"] == "fund" and e["side"] == "exit"), None),
    }
    return facts, {**s, "stop_from": stop_from, "target_from": target_from}


async def positions(db) -> tuple[list[dict], set[str], list[str]]:
    """Everything held -> (positions, accounts that were read properly, problems to show)."""
    out, read, errors = [], set(), []
    trades = journal.all_trades(db, "paper")
    auto = portfolio.paper_settings(db)["auto_stop"]
    for sym, lots in journal.open_by_ticker(trades).items():
        qty = sum(x["qty"] for x in lots)
        lv = journal.open_levels(trades, lots)
        out.append({"kind": "paper", "ticker": sym, "quantity": round(qty, 6), "opened": min(x["opened"] for x in lots),
                    "average_price": sum(x["qty"] * x["price"] for x in lots) / qty, "first_price": min(lots, key=lambda x: x["opened"])["price"],
                    "current_price": portfolio._last_known_price(db, sym), "price_currency": lots[0].get("currency") or "USD",
                    "stop": lv["stop"], "target": lv["target"], "auto_sell": [k for k in ("stop", "target") if auto and lv[k]]})
    read.add("paper")
    if settings.t212_key:
        acct = await portfolio.real(db)
        if acct.get("error"):
            errors.append(acct["error"])
        elif acct.get("total_value") is not None:
            read.add("real")
            from . import orders  # orders imports portfolio too
            stops: dict[str, float] = {}
            try:
                for o in await orders.pending(db):
                    sell = str(o.get("side") or "").upper() == "SELL" or (o.get("quantity") or 0) < 0
                    if sell and o.get("stop_price"):
                        stops[o["ticker"]] = max(stops.get(o["ticker"], 0), float(o["stop_price"]))
            except Exception as e:
                log.info("exit stops: %s", e)
            logged = journal.all_trades(db, "real")
            logged_lots = journal.open_by_ticker(logged)
            for p in acct.get("positions") or []:
                lots = logged_lots.get(p["ticker"], [])
                lv = journal.open_levels(logged, lots)
                out.append({"kind": "real", "ticker": p["ticker"], "name": p.get("name"), "quantity": p.get("quantity"),
                            "opened": p.get("opened") or (min(x["opened"] for x in lots) if lots else None),
                            "average_price": p.get("average_price"), "current_price": p.get("current_price"),
                            "price_currency": p.get("price_currency") or "USD", "stop": stops.get(p["ticker"]) or lv["stop"],
                            "stop_from": "t212" if p["ticker"] in stops else "trade", "target": lv["target"]})
    return out, read, errors


async def check(db, deep: bool = False) -> dict:
    """Judge every position. deep=True (the background job) also refreshes scores, filings and results dates;
    the app's own requests reuse what's saved so the page opens fast."""
    held, read, errors = await positions(db)
    try:
        down = (await risk.weather(db)).get("state") == "down"
    except Exception:
        down = False
    gate = asyncio.Semaphore(4)

    async def one(p: dict) -> dict:
        async with gate:
            facts, s = await _facts(db, p, deep)
        v = judge({**facts, "market_down": down})
        codes = [x["code"] for x in v["reasons"]]
        kept = s["kept_until"] > time.time() and set(codes) <= set(json.loads(s["kept"]))
        return {"kind": p["kind"], "ticker": p["ticker"], "name": p.get("name"), "quantity": p.get("quantity"), "opened": facts["opened"],
                "average_price": facts["entry"], "price": facts["price"], "currency": p.get("price_currency"), "style": s["style"],
                "style_label": screen.STYLE_LABELS[s["style"]], "style_from": s["style_from"], "stop": facts["stop"], "stop_from": s["stop_from"],
                "target": facts["target"], "target_from": s["target_from"], "auto_sell": p.get("auto_sell") or [],
                "score": facts["score"], "first_score": facts["first_score"], "kept": kept and v["action"] != "hold",
                "kept_until": s["kept_until"] if kept else None, **v}

    items = list(await asyncio.gather(*(one(p) for p in held)))
    order = {"sell": 0, "profit": 1, "watch": 2, "unknown": 3, "hold": 4}
    items.sort(key=lambda x: (x["kept"], order[x["action"]], -x["weight"], x["ticker"]))
    return {"items": items, "read": sorted(read), "errors": errors, "checked_at": time.time(), "styles": screen.STYLE_LABELS}


# ---- alerts ----------------------------------------------------------------------------------------------

def alert(db, kind: str, sym: str, action: str, title: str, text: str, price: float | None) -> None:
    _exec(db, "INSERT INTO exit_alerts(kind,ticker,at,action,title,text,price) VALUES(?,?,?,?,?,?,?)",
          (kind, sym, time.time(), action, title, text, price))


def alerts_since(db, since: float) -> list[dict]:
    since = max(since, time.time() - 86400)  # a phone that's been off (or a new install) isn't flooded with old ones
    return db.query("SELECT * FROM exit_alerts WHERE at > ? ORDER BY at", (since,))


def _alert_if_new(db, it: dict) -> bool:
    if it["action"] not in ("sell", "profit", "watch"):
        return False
    s = _state(db, it["kind"], it["ticker"])
    now = time.time()
    sent = {k: at for k, at in json.loads(s["alerted"]).items() if now - at < REMIND}
    kept = set(json.loads(s["kept"])) if s["kept_until"] > now else set()
    # Paper trades that sell themselves at the stop or target get their own "sold" alert instead.
    skip = set(it["auto_sell"])
    if it["action"] == "watch":
        codes = ["watch"] if not sent and not {x["code"] for x in it["reasons"]} <= kept else []
    else:
        clear = [x["code"] for x in it["reasons"] if x["weight"] >= SELL]
        codes = [c for c in clear if c not in skip] if clear else ["together"]
        if codes == ["together"] and {x["code"] for x in it["reasons"]} <= kept:
            codes = []
        codes = [c for c in codes if c not in sent and c not in kept]
    if not codes:
        return False
    name = f"{it['ticker']}{' (paper)' if it['kind'] == 'paper' else ''}"
    gain = f", {it['return_pct']:+.1f}%" if it["return_pct"] is not None else ""
    why = [x for x in it["reasons"] if x["code"] in codes] or it["reasons"]
    alert(db, it["kind"], it["ticker"], it["action"], f"{it['label']}: {name}{gain}", ". ".join(x["text"] for x in why[:3]) + ".", it["price"])
    _exec(db, "UPDATE exit_state SET alerted=? WHERE kind=? AND ticker=?", (json.dumps({**sent, **{c: now for c in codes}}), it["kind"], it["ticker"]))
    return True


async def run(db) -> list:
    net.LOW.set(True)  # background work: requests from the app go first
    res = await check(db, deep=True)
    for it in res["items"]:
        _alert_if_new(db, it)
    # Forget plans for positions that are gone, so buying the stock again starts fresh.
    held = {(x["kind"], x["ticker"]) for x in res["items"]}
    for s in db.query("SELECT kind, ticker FROM exit_state"):
        if s["kind"] in res["read"] and (s["kind"], s["ticker"]) not in held:
            _exec(db, "DELETE FROM exit_state WHERE kind=? AND ticker=?", (s["kind"], s["ticker"]))
    return []


# ---- your choices ------------------------------------------------------------------------------------------

async def _held(db, kind: str, sym: str) -> dict:
    p = next((x for x in (await positions(db))[0] if x["kind"] == kind and x["ticker"] == sym), None)
    if not p:
        raise ExitError(f"You don't hold any {sym} there.")
    _ensure_state(db, kind, sym, p.get("opened"))
    return p


async def set_plan(db, kind: str, sym: str, changes: dict) -> None:
    """Change how a position is judged. stop/target: a price, 0 for none, or None to go back to automatic."""
    sym = sym.upper().strip()
    p = await _held(db, kind, sym)
    s = _state(db, kind, sym)
    stop, target = changes.get("stop", s["stop"]), changes.get("target", s["target"])
    if stop and target and stop >= target:
        raise ExitError("The stop has to be below the target.")
    now = p.get("current_price")
    if kind == "paper":
        now = ((await market.chart(db, sym, "2y")) or {}).get("price") or now
    if now and changes.get("stop") and changes["stop"] >= now:
        raise ExitError(f"The stop has to be below today's price ({_p(now)}).")
    if now and changes.get("target") and changes["target"] <= now:
        raise ExitError(f"The target has to be above today's price ({_p(now)}).")
    if changes.get("style") and changes["style"] != s["style"]:
        # Scores differ between styles, so the score to compare with starts again too.
        _exec(db, "UPDATE exit_state SET style=?, style_from='you', first_score=NULL WHERE kind=? AND ticker=?", (changes["style"], kind, sym))
    for col in ("stop", "target"):
        if col not in changes:
            continue
        v = changes[col]
        if kind == "paper":  # keep the trade itself in step, so auto-sell uses the same level
            ids = [x["trade_id"] for x in journal.open_by_ticker(journal.all_trades(db, "paper")).get(sym, [])]
            for i in ids:
                _exec(db, f"UPDATE trades SET {col}=? WHERE id=?", (v or None, i))
        _exec(db, f"UPDATE exit_state SET {col}=? WHERE kind=? AND ticker=?", (v, kind, sym))
    _exec(db, "UPDATE exit_state SET alerted='{}', kept='[]', kept_until=0 WHERE kind=? AND ticker=?", (kind, sym))
    log.info("exit plan %s %s: %s (held %s)", kind, sym, changes, p.get("quantity"))


async def keep(db, kind: str, sym: str) -> None:
    """Keep holding: quiet the reasons showing now for a week. A new reason still alerts."""
    sym = sym.upper().strip()
    it = next((x for x in (await check(db))["items"] if x["kind"] == kind and x["ticker"] == sym), None)
    if not it:
        raise ExitError(f"You don't hold any {sym} there.")
    codes = [x["code"] for x in it["reasons"]]
    _exec(db, "UPDATE exit_state SET kept=?, kept_until=? WHERE kind=? AND ticker=?", (json.dumps(codes), time.time() + KEEP, kind, sym))
