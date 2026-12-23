"""NexusMarkets server: collects signals on a schedule and serves them to the Nexus app."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import logging
import time
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

from . import company as companymod, exits as exitsmod, enrich as enrichmod, journal, picks as picksmod, screen as screenmod, watch as watchmod, portfolio as portfoliomod, orders as ordersmod, groups as groupsmod, risk as riskmod, scorecard as scorecardmod, net, review as reviewmod, scoring, signals
from .config import settings
from .db import Db
from .sources import congress, funds, insiders, market, t212, trump

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("nexusmarkets")

db: Db | None = None
status: dict[str, dict] = {}


_memo: dict[str, tuple[float, object]] = {}


async def memo(key: str, ttl: float, fn):
    """Keeps slow, rarely-changing responses in memory for a few minutes so pages open fast."""
    hit = _memo.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = await fn()
    _memo[key] = (time.time(), val)
    return val


def forget(prefix: str) -> None:
    for k in [k for k in _memo if k.startswith(prefix)]:
        _memo.pop(k, None)


def get_db() -> Db:
    assert db is not None
    return db


async def run_job(name: str, fn) -> None:
    started = time.time()
    try:
        result = await fn(get_db())
        new = []
        if isinstance(result, list):
            new = get_db().upsert_events(result)
            if new:
                scoring.rescore_all(get_db())
        status[name] = {"ok": True, "at": started, "new": len(new), "took_s": round(time.time() - started, 1)}
    except Exception as e:
        log.exception("%s failed", name)
        status[name] = {"ok": False, "at": started, "error": str(e)[:300]}


async def loop(name: str, fn, minutes: int, delay: float = 0) -> None:
    await asyncio.sleep(delay)
    while True:
        await run_job(name, fn)
        wait = max(1, minutes)
        if not status.get(name, {}).get("ok", True):
            wait = min(wait, 10)  # failed (rate limit, site down): try again soon, not tomorrow
        await asyncio.sleep(wait * 60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global db
    db = Db(settings.db_path)
    journal.ensure(db)
    picksmod.ensure(db)
    watchmod.ensure(db)
    portfoliomod.ensure(db)
    ordersmod.ensure(db)
    groupsmod.ensure(db)
    scorecardmod.ensure(db)
    exitsmod.ensure(db)
    if not settings.api_token:
        log.warning("API_TOKEN is empty: anyone who can reach this server can read it. Set one in .env.")
    tasks = []
    if settings.enable_congress:
        tasks.append(loop("congress", congress.collect, settings.congress_interval(), 2))
    if settings.enable_insiders:
        tasks.append(loop("insiders", insiders.collect, settings.every_insiders, 10))
    if settings.enable_funds:
        tasks.append(loop("funds", funds.collect, settings.every_funds, 30))
    if settings.enable_trump:
        tasks.append(loop("trump", trump.collect, settings.every_trump, 60))
    tasks.append(loop("t212", t212.refresh, 24 * 60, 5))
    tasks.append(loop("signal_stats", signals.run, 12 * 60, 15 * 60))
    tasks.append(loop("enrich", enrichmod.run, 30, 4 * 60))
    tasks.append(loop("screen", screenmod.run, 5, 7 * 60))  # checks every 5 min whether the nightly scan is due
    tasks.append(loop("watch", watchmod.run, 30, 3 * 60))
    tasks.append(loop("portfolio", portfoliomod.daily, 60, 9 * 60))
    tasks.append(loop("picks", picksmod.daily_job, 10, 6 * 60))
    tasks.append(loop("orders", ordersmod.follow, 2, 90))
    tasks.append(loop("paper_autostop", portfoliomod.auto_stop, 15, 5 * 60))
    tasks.append(loop("exits", exitsmod.run, 15, 6 * 60))
    tasks.append(loop("autotune", scorecardmod.tune, 360, 20 * 60))
    running = [asyncio.create_task(t) for t in tasks]
    yield
    for t in running:
        t.cancel()
    await net.close()


app = FastAPI(title="NexusMarkets", lifespan=lifespan)


def auth(authorization: str | None = Header(default=None)) -> None:
    if settings.api_token and authorization != f"Bearer {settings.api_token}":
        raise HTTPException(401, "Bad or missing token")


async def enrich(items: list[dict], perf: bool = True) -> list[dict]:
    d = get_db()

    async def one(e: dict) -> dict:
        e["t212"] = t212.availability(d, e.get("ticker"))
        if perf and e.get("ticker"):
            e["since_disclosed"] = await market.performance_since(d, e["ticker"], e.get("disclosed_on") or e.get("traded_on"))
        return e
    return list(await asyncio.gather(*(one(e) for e in items)))


# ---- feed ------------------------------------------------------------------------------

@app.get("/api/health")
async def health():
    return {"ok": True, "jobs": status, "sec_ready": settings.sec_ready, "t212": bool(settings.t212_key),
            "bargo_key": bool(settings.bargo_key), "credit": congress.ATTRIBUTION}


@app.get("/api/diag/prices", dependencies=[Depends(auth)])
async def diag_prices(sym: str = "SPY"):
    """Which price sources answer from this server (needs the token; keys are blanked out)."""
    out = {}
    for name, url, params in [
        ("yahoo", f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}", {"range": "5d", "interval": "1d"}),
        ("stooq", "https://stooq.com/q/d/l/", {"s": sym.lower() + ".us", "i": "d"}),
        ("finnhub", "https://finnhub.io/api/v1/quote", {"symbol": sym, "token": settings.finnhub_key}),
        ("nasdaq", f"https://api.nasdaq.com/api/quote/{sym}/historical", {"assetclass": "etf", "limit": 5}),
        ("tiingo", f"https://api.tiingo.com/tiingo/daily/{sym.lower()}/prices", {"token": settings.tiingo_key}),
    ]:
        if name == "tiingo" and not settings.tiingo_key:
            out[name] = {"ok": False, "error": "no TIINGO_API_KEY set"}
            continue
        try:
            hdrs = {"Accept": "application/json", "Origin": "https://www.nasdaq.com", "Referer": "https://www.nasdaq.com/"} if name == "nasdaq" else None
            r = await net.get(url, params=params, headers=hdrs)
            out[name] = {"ok": True, "status": r.status_code, "sample": _redact(r.text[:120])}
        except Exception as e:
            out[name] = {"ok": False, "error": _redact(str(e)[:200])}
    return out


def _redact(text: str) -> str:
    """Never echo API keys back, even inside an error message that quotes the request URL."""
    for secret in (settings.finnhub_key, settings.bargo_key, settings.t212_key, settings.t212_secret, settings.api_token):
        if secret:
            text = text.replace(secret, "***")
    return re.sub(r"(token|apikey|api_key)=[^&\s]+", r"\1=***", text)


@app.get("/api/feed", dependencies=[Depends(auth)])
async def feed(limit: int = Query(40, le=200), source: str | None = None, min_score: int = 0,
               since: float | None = None, ticker: str | None = None, perf: bool = True):
    items = get_db().feed(limit, source, min_score, since, ticker)
    return {"items": await enrich(items, perf and limit <= 60), "credit": congress.ATTRIBUTION, "now": time.time()}


@app.get("/api/summary", dependencies=[Depends(auth)])
async def summary(days: int = 7, top: int = 5):
    d = get_db()
    cutoff = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    rows = d.query("SELECT * FROM events WHERE COALESCE(disclosed_on, traded_on, '') >= ? ORDER BY score DESC, created_at DESC LIMIT ?",
                   (cutoff, top))
    counts = {r["source"]: r["n"] for r in d.query(
        "SELECT source, COUNT(*) AS n FROM events WHERE COALESCE(disclosed_on, traded_on, '') >= ? GROUP BY source", (cutoff,))}
    hot = d.query(
        "SELECT ticker, COUNT(DISTINCT source) AS sources, COUNT(*) AS n, MAX(score) AS top FROM events "
        "WHERE ticker IS NOT NULL AND side IN ('buy','new','add') AND COALESCE(disclosed_on, traded_on, '') >= ? "
        "GROUP BY ticker ORDER BY sources DESC, n DESC, top DESC LIMIT 6",
        ((dt.date.today() - dt.timedelta(days=30)).isoformat(),))
    return {"top": await enrich(rows), "counts": counts, "hot": hot, "credit": congress.ATTRIBUTION, "now": time.time()}


@app.get("/api/ticker/{symbol}", dependencies=[Depends(auth)])
async def ticker(symbol: str):
    return await memo(f"ticker:{symbol.upper()}", 300, lambda: _ticker(symbol))


async def _ticker(symbol: str):
    d, sym = get_db(), symbol.upper()
    c = await market.chart(d, sym, "5y")
    quote = None
    if c:
        series = c["series"]
        prev = series[-2][1] if len(series) >= 2 else c.get("prev_close")
        quote = {"price": c.get("price"), "prev_close": prev, "currency": c.get("currency"), "name": c.get("name")}
    return {
        "symbol": sym,
        "quote": quote,
        "series": c["series"] if c else [],   # up to 5 years of daily closes; the app picks the range
        "events": await enrich(d.feed(100, ticker=sym), perf=True),
        "news": await market.news(d, sym),
        "t212": t212.availability(d, sym),
    }


@app.get("/api/company/{symbol}", dependencies=[Depends(auth)])
async def company(symbol: str):
    return await companymod.company(get_db(), symbol)


@app.get("/api/review/{symbol}", dependencies=[Depends(auth)])
async def review(symbol: str, fresh: bool = False):
    """The stock's Nexus review. Reuses the one from the latest picks run (or an earlier visit) so a pick opens
    instantly with the same score; fresh=true re-scores with the latest prices and news."""
    rv = None if fresh else reviewmod.cached(get_db(), symbol)
    if rv is None:
        rv = await reviewmod.review(get_db(), symbol)
    rv = dict(rv)
    rv["pick"] = picksmod.todays_pick(get_db(), symbol)
    return rv


@app.get("/api/search", dependencies=[Depends(auth)])
async def search(q: str):
    from . import names
    await names.ensure_loaded(get_db())
    return {"results": reviewmod.search(q)}


@app.get("/api/picks", dependencies=[Depends(auth)])
async def picks(track: bool = True):
    d = get_db()
    today = picksmod.view(d) if d.get_kv("picks_all") else json.loads(d.get_kv("picks_today") or '{"day": null, "picks": [], "pending": true}')
    out = {"today": today, "settings": picks_settings_now(), "progress": picksmod.progress(d)}
    out["track"] = picks_track(d) if track else None
    return out


_track_task: asyncio.Task | None = None


def picks_track(d) -> dict:
    """How past picks did. Looking up every past pick's price takes a while, so this never waits for it:
    it returns the last result straight away and works out a new one in the background when it's 30+ minutes old."""
    global _track_task
    last = json.loads(d.get_kv("picks_track_json") or "{}")
    if time.time() - last.get("at", 0) > 1800 and not (_track_task and not _track_task.done()):
        async def refresh():
            from . import net as net_
            net_.LOW.set(True)
            try:
                t = await picksmod.history(d)
                d.set_kv("picks_track_json", json.dumps({**t, "at": time.time()}))
            except Exception:
                log.exception("picks track record")
        _track_task = asyncio.create_task(refresh())
    return last or {"history": [], "judged": 0, "beat_spy": 0, "pending": True}


@app.get("/api/picks/progress", dependencies=[Depends(auth)])
async def picks_progress():
    return picksmod.progress(get_db())


@app.post("/api/picks/rebuild", dependencies=[Depends(auth)])
async def picks_rebuild():
    d = get_db()
    if not picksmod.progress(d).get("running"):
        picksmod._set_progress(d, running=True, done=0, total=0, started_at=time.time())
        asyncio.create_task(run_job("picks", lambda db_: picksmod.build(db_)))
    return picksmod.progress(d)


def picks_settings_now() -> dict:
    d = get_db()
    every = picksmod.interval(d)
    last = json.loads(d.get_kv("picks_all") or d.get_kv("picks_today") or "{}")
    return {"interval": every, "options": picksmod.LABELS, "last_built": last.get("built_at"),
            "next_at": picksmod.next_run(dt.datetime.now(dt.timezone.utc), every, last),
            "style": picksmod.style(d), "styles": screenmod.STYLE_LABELS, "style_hints": screenmod.STYLE_HINTS,
            "max_picks": picksmod.max_picks(d), "min_score": picksmod.min_score(d)}


class PicksSettingsIn(BaseModel):
    interval: Literal["hourly", "4h", "daily", "weekly"] | None = None
    style: Literal["spec", "swing", "growth", "quality"] | None = None
    max_picks: int | None = Field(default=None, ge=1, le=10)
    min_score: int | None = Field(default=None, ge=45, le=85)


@app.put("/api/picks/settings", dependencies=[Depends(auth)])
async def set_picks_settings(p: PicksSettingsIn):
    d = get_db()
    if p.interval:
        d.set_kv("picks_interval", p.interval)
    changed = False
    if p.style and p.style != picksmod.style(d):
        d.set_kv("picks_style", p.style)
        changed = True
    if p.max_picks is not None and p.max_picks != picksmod.max_picks(d):
        d.set_kv("picks_max", str(p.max_picks))
        changed = True
    if p.min_score is not None and p.min_score != picksmod.min_score(d):
        d.set_kv("picks_min_score", str(p.min_score))
        changed = True
    if changed:
        if picksmod.is_stale(d) and not picksmod.progress(d).get("running"):
            asyncio.create_task(run_job("picks", lambda db_: picksmod.build(db_)))  # no saved list for this style yet
        else:
            picksmod.view(d)  # every style is already scored: just re-filter
    return picks_settings_now()


@app.get("/api/portfolio", dependencies=[Depends(auth)])
async def portfolio(kind: Literal["paper", "real"] = "paper"):
    d = get_db()
    return await (portfoliomod.real(d) if kind == "real" else portfoliomod.paper(d))


class PaperSettingsIn(BaseModel):
    start_cash: float | None = Field(default=None, gt=0, le=100_000_000)
    currency: Literal["EUR", "USD", "GBP"] | None = None
    fx_fee: bool | None = None
    auto_stop: bool | None = None


@app.put("/api/portfolio/paper", dependencies=[Depends(auth)])
async def set_paper(p: PaperSettingsIn):
    portfoliomod.set_paper_settings(get_db(), p.start_cash, p.currency, p.fx_fee, p.auto_stop)
    return await portfoliomod.paper(get_db())


class PaperResetIn(BaseModel):
    start_cash: float | None = Field(default=None, gt=0, le=100_000_000)
    currency: Literal["EUR", "USD", "GBP"] | None = None


@app.post("/api/portfolio/paper/reset", dependencies=[Depends(auth)])
async def reset_paper(p: PaperResetIn):
    return await portfoliomod.reset_paper(get_db(), p.start_cash, p.currency)


class CashIn(BaseModel):
    amount: float = Field(ge=-100_000_000, le=100_000_000)


@app.post("/api/portfolio/paper/cash", dependencies=[Depends(auth)])
async def paper_cash(c: CashIn):
    portfoliomod.move_cash(get_db(), c.amount)
    return await portfoliomod.paper(get_db())


# ---- nightly scan --------------------------------------------------------------------------

def scan_status() -> dict:
    d = get_db()
    last = json.loads(d.get_kv("scan_last") or "{}")
    nxt = screenmod.next_start(d)
    return {"last": last, "next_at": nxt.timestamp(), "ready_by": screenmod.ready_by(d), "timezone": settings.timezone,
            "start_hours_before": screenmod.SCAN_HOURS, "progress": screenmod.progress(d), "picks_progress": picksmod.progress(d),
            "sources": {"finnhub": bool(settings.finnhub_key), "sec": settings.sec_ready, "t212_instruments": d.t212_count(),
                        "t212_trading": ordersmod.status()["enabled"]},
            "jobs": {k: v for k, v in status.items() if k in ("screen", "picks", "t212", "insiders", "congress")}}


@app.get("/api/scan", dependencies=[Depends(auth)])
async def scan_get():
    return scan_status()


class ScanIn(BaseModel):
    ready_by: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")


@app.put("/api/scan", dependencies=[Depends(auth)])
async def scan_put(s: ScanIn):
    get_db().set_kv("scan_ready_by", s.ready_by)
    return scan_status()


@app.get("/api/diag/scan", dependencies=[Depends(auth)])
async def diag_scan():
    """How big the full scan's stock list is, and why."""
    d = get_db()
    with d.lock:
        t212_us = d.conn.execute("SELECT COUNT(DISTINCT symbol) FROM t212 WHERE ticker LIKE '%\\_US\\_EQ' ESCAPE '\\' AND type='STOCK'").fetchone()[0]
        fresh = d.conn.execute("SELECT COUNT(*) FROM cache WHERE k LIKE 'metric:%' AND at > ?", (time.time() - 18 * 3600,)).fetchone()[0]
    listed = await screenmod._all_listed(d)
    uni = await screenmod.us_universe(d)
    sj = json.loads(d.get_kv("screen_json") or "{}")
    return {"t212_us_stocks": t212_us, "nasdaq_list": len(listed), "scan_universe": len(uni), "metrics_cached_18h": fresh,
            "last": json.loads(d.get_kv("scan_last") or "{}"), "progress": screenmod.progress(d),
            "screen": {"day": sj.get("day"), "v": sj.get("v"), "count": sj.get("count")}}


@app.post("/api/scan/force", dependencies=[Depends(auth)])
async def scan_force():
    d = get_db()
    if not screenmod.progress(d).get("running"):
        d.set_kv("scan_force", "1")
        screenmod._progress(d, running=True, stage="list", done=0, total=0, started_at=time.time(), forced=True)
        asyncio.create_task(run_job("screen", screenmod.run))
    return scan_status()


# ---- scorecard & risk ------------------------------------------------------------------------

@app.get("/api/scorecard", dependencies=[Depends(auth)])
async def scorecard_get(horizon: int = Query(90, ge=7, le=365)):
    return await memo(f"scorecard:{horizon}", 3600, lambda: scorecardmod.build(get_db(), horizon))


class TuneIn(BaseModel):
    autotune: bool


@app.put("/api/scorecard", dependencies=[Depends(auth)])
async def scorecard_put(t: TuneIn):
    get_db().set_kv("autotune", "on" if t.autotune else "off")
    return scorecardmod.settings(get_db())


@app.get("/api/risk", dependencies=[Depends(auth)])
async def risk_get():
    return {"settings": riskmod.settings(get_db()), "weather": await riskmod.weather(get_db())}


class RiskIn(BaseModel):
    risk_pct: float | None = Field(default=None, ge=0.1, le=5)
    max_open: int | None = Field(default=None, ge=1, le=50)
    max_stock_pct: float | None = Field(default=None, ge=1, le=100)
    max_sector_pct: float | None = Field(default=None, ge=5, le=100)
    spec_total_pct: float | None = Field(default=None, ge=0, le=100)
    max_order: float | None = Field(default=None, ge=0)
    always_stop: bool | None = None
    weather_filter: bool | None = None


@app.put("/api/risk", dependencies=[Depends(auth)])
async def risk_put(r: RiskIn):
    riskmod.save(get_db(), r.model_dump())
    return await risk_get()


class SizeIn(BaseModel):
    ticker: str
    price: float = Field(gt=0)
    stop: float | None = None
    kind: Literal["real", "paper"] = "real"
    style: str | None = None


@app.post("/api/risk/size", dependencies=[Depends(auth)])
async def risk_size(z: SizeIn):
    return await riskmod.size(get_db(), z.ticker.upper(), z.price, z.stop, z.kind, z.style)


# ---- groups -------------------------------------------------------------------------------

class GroupPreviewIn(BaseModel):
    source: str = "picks"
    n: int = Field(5, ge=1, le=20)
    weighting: Literal["equal", "score", "risk"] = "equal"
    min_score: int = Field(0, ge=0, le=100)
    max_per_sector: int | None = Field(2, ge=1, le=20)
    amount: float = Field(0, ge=0)


class GroupItem(BaseModel):
    ticker: str
    weight: float = Field(gt=0)


class GroupIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    kind: Literal["paper", "real"] = "paper"
    source: str | None = None
    items: list[GroupItem]
    amount: float = Field(0, ge=0)
    also_pie: bool = False


class GroupEditIn(BaseModel):
    name: str | None = Field(default=None, max_length=40)
    targets: dict[str, float] | None = None


class PlanIn(BaseModel):
    action: Literal["add", "rebalance", "sell_all"]
    amount: float = Field(0, ge=0)


class ExecIn(BaseModel):
    orders: list[dict]


def _gerr(e: Exception) -> HTTPException:
    return HTTPException(400, str(e))


@app.get("/api/groups", dependencies=[Depends(auth)])
async def groups_list():
    return {"groups": await memo("groups", 120, lambda: groupsmod.listing(get_db())), "sources": groupsmod.SOURCES}


@app.post("/api/groups/preview", dependencies=[Depends(auth)])
async def groups_preview(g: GroupPreviewIn):
    try:
        return await groupsmod.preview(get_db(), g.model_dump())
    except groupsmod.GroupError as e:
        raise _gerr(e)


@app.post("/api/groups", dependencies=[Depends(auth)])
async def groups_create(g: GroupIn):
    forget("groups")
    try:
        return await groupsmod.create(get_db(), {**g.model_dump(), "items": [i.model_dump() for i in g.items]})
    except groupsmod.GroupError as e:
        raise _gerr(e)


@app.get("/api/groups/{gid}", dependencies=[Depends(auth)])
async def groups_get(gid: int):
    try:
        return await groupsmod.detail(get_db(), gid)
    except groupsmod.GroupError as e:
        raise HTTPException(404, str(e))


@app.put("/api/groups/{gid}", dependencies=[Depends(auth)])
async def groups_edit(gid: int, g: GroupEditIn):
    forget("groups")
    try:
        groupsmod.update(get_db(), gid, g.name, g.targets)
        return await groupsmod.detail(get_db(), gid)
    except groupsmod.GroupError as e:
        raise _gerr(e)


@app.delete("/api/groups/{gid}", dependencies=[Depends(auth)])
async def groups_close(gid: int):
    forget("groups")
    groupsmod.close(get_db(), gid)
    return {"ok": True}


@app.post("/api/groups/{gid}/plan", dependencies=[Depends(auth)])
async def groups_plan(gid: int, p: PlanIn):
    try:
        return await groupsmod.plan(get_db(), gid, p.action, p.amount)
    except groupsmod.GroupError as e:
        raise _gerr(e)


@app.post("/api/groups/{gid}/execute", dependencies=[Depends(auth)])
async def groups_execute(gid: int, x: ExecIn):
    forget("groups")
    try:
        await groupsmod.execute_paper(get_db(), gid, x.orders)
        return await groupsmod.detail(get_db(), gid)
    except groupsmod.GroupError as e:
        raise _gerr(e)


class WatchIn(BaseModel):
    ticker: str = Field(min_length=1, max_length=12)
    note: str | None = Field(default=None, max_length=500)


@app.get("/api/watchlist", dependencies=[Depends(auth)])
async def watchlist():
    return await watchmod.listing(get_db())


@app.post("/api/watchlist", dependencies=[Depends(auth)])
async def watch_add(w: WatchIn):
    return await watchmod.add(get_db(), w.ticker, w.note)


@app.delete("/api/watchlist/{ticker}", dependencies=[Depends(auth)])
async def watch_remove(ticker: str):
    if not watchmod.remove(get_db(), ticker):
        raise HTTPException(404, "Not on the watchlist")
    return {"ok": True}


@app.get("/api/watchlist/alerts", dependencies=[Depends(auth)])
async def watch_alerts(since: float = 0):
    return {"alerts": watchmod.alerts_since(get_db(), since), "now": time.time()}


# ---- when to sell ---------------------------------------------------------------------------

@app.get("/api/exits", dependencies=[Depends(auth)])
async def exits_get():
    return await exitsmod.check(get_db())


@app.get("/api/exits/alerts", dependencies=[Depends(auth)])
async def exits_alerts(since: float = 0):
    return {"alerts": exitsmod.alerts_since(get_db(), since), "now": time.time()}


class ExitPlanIn(BaseModel):
    """Only the fields sent are changed. stop/target: a price, 0 for none, null for automatic."""
    style: Literal["spec", "swing", "growth", "quality"] | None = None
    stop: float | None = Field(default=None, ge=0)
    target: float | None = Field(default=None, ge=0)


@app.put("/api/exits/{kind}/{ticker}", dependencies=[Depends(auth)])
async def exits_plan(kind: Literal["paper", "real"], ticker: str, p: ExitPlanIn):
    try:
        await exitsmod.set_plan(get_db(), kind, ticker, p.model_dump(exclude_unset=True))
    except exitsmod.ExitError as e:
        raise HTTPException(400, str(e))
    return await exitsmod.check(get_db())


@app.post("/api/exits/{kind}/{ticker}/keep", dependencies=[Depends(auth)])
async def exits_keep(kind: Literal["paper", "real"], ticker: str):
    try:
        await exitsmod.keep(get_db(), kind, ticker)
    except exitsmod.ExitError as e:
        raise HTTPException(400, str(e))
    return await exitsmod.check(get_db())


@app.get("/api/screen", dependencies=[Depends(auth)])
async def screen_results():
    raw = get_db().get_kv("screen_json")
    return json.loads(raw) if raw else {"day": None, "top": [], "pending": True}


@app.get("/api/quotes", dependencies=[Depends(auth)])
async def quotes(symbols: str = "", holdings: bool = False, watch: bool = False):
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    if syms:
        get_db().set_kv("watchlist", ",".join(syms))  # the market-wide screen includes your watchlist
    if watch:
        for t in watchmod.tickers(get_db()):
            if t not in syms:
                syms.append(t)
    if holdings:
        _, open_lots, _ = journal.match_fifo(journal.all_trades(get_db()))
        for lot in open_lots:
            if lot["ticker"] not in syms:
                syms.append(lot["ticker"])
    return {"quotes": await companymod.quotes(get_db(), syms)}


@app.get("/api/signals/stats", dependencies=[Depends(auth)])
async def signal_stats():
    raw = get_db().get_kv("signal_stats_json")
    return json.loads(raw) if raw else {"pending": True, "note": "Worked out twice a day; check back later."}


@app.post("/api/refresh/{job}", dependencies=[Depends(auth)])
async def refresh(job: str):
    jobs = {"congress": congress.collect, "insiders": insiders.collect, "funds": funds.collect,
            "trump": trump.collect, "t212": t212.refresh, "signal_stats": signals.run, "enrich": enrichmod.run, "picks": picksmod.build,
            "screen": lambda d: screenmod.run(d, force=True)}
    if job not in jobs:
        raise HTTPException(404, "Unknown job")
    await run_job(job, jobs[job])
    return status[job]


# ---- trading on Trading 212 -------------------------------------------------------------

class OrderIn(BaseModel):
    ticker: str = Field(min_length=1, max_length=12)
    side: Literal["buy", "sell"]
    type: Literal["market", "limit", "stop"] = "market"
    amount: float = Field(gt=0)
    amount_kind: Literal["value", "shares"] = "value"
    limit_price: float | None = Field(default=None, gt=0)
    stop_price: float | None = Field(default=None, gt=0)
    stop_loss: float | None = Field(default=None, gt=0)
    good_till_cancel: bool = False
    things_to_know: list[str] = Field(default_factory=list, max_length=5)


class ConfirmIn(BaseModel):
    preview_id: str = Field(min_length=8, max_length=64)


def _order_error(e: Exception) -> HTTPException:
    return HTTPException(400, str(e))


@app.get("/api/orders/status", dependencies=[Depends(auth)])
async def orders_status():
    return ordersmod.status()


@app.post("/api/orders/preview", dependencies=[Depends(auth)])
async def order_preview(o: OrderIn):
    if o.type == "limit" and not o.limit_price:
        raise HTTPException(400, "Set a limit price.")
    if o.type == "stop" and not o.stop_price:
        raise HTTPException(400, "Set a stop price.")
    try:
        return await ordersmod.preview(get_db(), o.model_dump())
    except ordersmod.OrderError as e:
        raise _order_error(e)


@app.post("/api/orders/confirm", dependencies=[Depends(auth)])
async def order_confirm(c: ConfirmIn):
    try:
        return await ordersmod.confirm(get_db(), c.preview_id)
    except ordersmod.OrderError as e:
        raise _order_error(e)


class BatchIn(BaseModel):
    items: list[OrderIn] = Field(min_length=1, max_length=20)
    group_id: int | None = None


class BatchConfirmIn(BaseModel):
    batch_id: str = Field(min_length=8, max_length=64)


@app.post("/api/orders/preview_batch", dependencies=[Depends(auth)])
async def order_preview_batch(b: BatchIn):
    try:
        return await ordersmod.preview_batch(get_db(), [i.model_dump() for i in b.items], b.group_id)
    except ordersmod.OrderError as e:
        raise _order_error(e)


@app.post("/api/orders/confirm_batch", dependencies=[Depends(auth)])
async def order_confirm_batch(c: BatchConfirmIn):
    forget("groups")
    try:
        return await ordersmod.confirm_batch(get_db(), c.batch_id)
    except ordersmod.OrderError as e:
        raise _order_error(e)


@app.get("/api/orders", dependencies=[Depends(auth)])
async def orders_list():
    try:
        open_ = await ordersmod.pending(get_db())
        err = None
    except ordersmod.OrderError as e:
        open_, err = [], str(e)
    except Exception as e:
        open_, err = [], _redact(str(e))
    return {"open": open_, "recent": ordersmod.recent(get_db()), "error": err, **ordersmod.status()}


@app.delete("/api/orders/{t212_id}", dependencies=[Depends(auth)])
async def order_cancel(t212_id: int):
    try:
        await ordersmod.cancel(get_db(), t212_id)
    except ordersmod.OrderError as e:
        raise _order_error(e)
    return {"ok": True}


# ---- journal ---------------------------------------------------------------------------

class TradeIn(BaseModel):
    ticker: str = Field(min_length=1, max_length=12)
    side: Literal["buy", "sell"]
    qty: float = Field(gt=0)
    price: float = Field(gt=0)
    currency: str | None = None
    fees: float = 0
    traded_on: dt.date
    signal: Literal["congress", "insider", "fund", "trump", "news", "own", "other"] = "own"
    event_id: str | None = None
    note: str | None = Field(default=None, max_length=2000)
    kind: Literal["paper", "real"] = "paper"
    stop: float | None = Field(default=None, gt=0)
    target: float | None = Field(default=None, gt=0)

    def as_dict(self) -> dict:
        d = self.model_dump()
        d["traded_on"] = self.traded_on.isoformat()
        return d


@app.get("/api/journal/trades", dependencies=[Depends(auth)])
async def list_trades(kind: str | None = None):
    return {"trades": journal.all_trades(get_db(), kind)}


@app.post("/api/journal/trades", dependencies=[Depends(auth)])
async def add_trade(t: TradeIn):
    return {"id": journal.add(get_db(), t.as_dict())}


@app.put("/api/journal/trades/{trade_id}", dependencies=[Depends(auth)])
async def edit_trade(trade_id: int, t: TradeIn):
    if not journal.update(get_db(), trade_id, t.as_dict()):
        raise HTTPException(404, "No such trade")
    return {"ok": True}


@app.delete("/api/journal/trades/{trade_id}", dependencies=[Depends(auth)])
async def delete_trade(trade_id: int):
    if not journal.delete(get_db(), trade_id):
        raise HTTPException(404, "No such trade")
    return {"ok": True}


@app.get("/api/journal/report", dependencies=[Depends(auth)])
async def journal_report(kind: str | None = None):
    return await journal.report(get_db(), kind if kind in journal.KINDS else None)


class SkipIn(BaseModel):
    ticker: str = Field(min_length=1, max_length=12)
    price: float | None = None
    decided_on: dt.date = Field(default_factory=dt.date.today)
    event_id: str | None = None
    score: int | None = None
    note: str | None = Field(default=None, max_length=2000)


@app.post("/api/journal/skips", dependencies=[Depends(auth)])
async def add_skip(s: SkipIn):
    d = s.model_dump()
    d["decided_on"] = s.decided_on.isoformat()
    return {"id": journal.add_skip(get_db(), d)}


@app.delete("/api/journal/skips/{skip_id}", dependencies=[Depends(auth)])
async def delete_skip(skip_id: int):
    if not journal.delete_skip(get_db(), skip_id):
        raise HTTPException(404, "No such skip")
    return {"ok": True}


@app.get("/api/journal/skips", dependencies=[Depends(auth)])
async def skips():
    return await journal.skips_report(get_db())
