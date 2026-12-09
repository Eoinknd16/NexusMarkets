"""Order flow tests. Trading 212 is always faked: nothing here talks to a real account."""
import asyncio
import datetime as dt
import time

import pytest

from nexusmarkets import journal, net, orders, portfolio
from nexusmarkets.config import settings
from nexusmarkets.db import Db
from nexusmarkets.sources import market


class Resp:
    def __init__(self, data):
        self._d = data

    def json(self):
        return self._d


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = Db(str(tmp_path / "o.db"))
    journal.ensure(db)
    portfolio.ensure(db)
    orders.ensure(db)
    db.replace_t212([{"symbol": "CRDO", "ticker": "CRDO_US_EQ", "name": "Credo", "isin": "x", "currency": "USD", "type": "STOCK"}])
    db.cache_put("ecb_rates", {"EUR": 1.0, "USD": 1.25})
    monkeypatch.setattr(settings, "t212_key", "k")
    monkeypatch.setattr(settings, "t212_secret", "s")
    monkeypatch.setattr(settings, "trading_enabled", True)
    monkeypatch.setattr(settings, "max_order_value", 0)

    async def live(db_, sym):
        return {"price": 100.0}
    monkeypatch.setattr(market, "_live", live)

    async def real(db_):
        return {"currency": "EUR", "cash": 1000.0, "positions": [{"t212_ticker": "CRDO_US_EQ", "quantity": 2.5}]}
    monkeypatch.setattr(portfolio, "real", real)
    sent = []

    async def send(method, url, headers=None, json=None):
        sent.append((method, url, json))
        return Resp({"id": 555, "status": "NEW"})
    monkeypatch.setattr(net, "send", send)
    return db, sent


def test_preview_value_to_shares(env):
    db, sent = env
    p = asyncio.run(orders.preview(db, {"ticker": "crdo", "side": "buy", "type": "market", "amount": 400,
                                        "amount_kind": "value", "stop_loss": 92}))
    # €400 = $500 → 5 shares at $100
    assert p["quantity"] == 5 and p["t212_ticker"] == "CRDO_US_EQ" and p["est_value_account"] == 400
    assert p["max_loss_account"] == 32.0
    assert sent == []  # a preview never sends anything


def test_confirm_once(env):
    db, sent = env
    p = asyncio.run(orders.preview(db, {"ticker": "CRDO", "side": "sell", "type": "limit", "amount": 9,
                                        "amount_kind": "shares", "limit_price": 120}))
    assert p["quantity"] == 2.5  # capped at what you hold
    r = asyncio.run(orders.confirm(db, p["preview_id"]))
    assert r["t212_id"] == 555
    assert sent[0][1].endswith("/orders/limit") and sent[0][2]["quantity"] == -2.5 and sent[0][2]["limitPrice"] == 120
    with pytest.raises(orders.OrderError, match="already sent"):
        asyncio.run(orders.confirm(db, p["preview_id"]))
    assert len(sent) == 1


def test_guards(env, monkeypatch):
    db, _ = env
    with pytest.raises(orders.OrderError, match="Not enough cash"):
        asyncio.run(orders.preview(db, {"ticker": "CRDO", "side": "buy", "amount": 5000}))
    with pytest.raises(orders.OrderError, match="below"):
        asyncio.run(orders.preview(db, {"ticker": "CRDO", "side": "buy", "amount": 100, "stop_loss": 150}))
    monkeypatch.setattr(settings, "max_order_value", 50)
    with pytest.raises(orders.OrderError, match="limit"):
        asyncio.run(orders.preview(db, {"ticker": "CRDO", "side": "buy", "amount": 100}))
    monkeypatch.setattr(settings, "trading_enabled", False)
    with pytest.raises(orders.OrderError, match="switched off"):
        asyncio.run(orders.preview(db, {"ticker": "CRDO", "side": "buy", "amount": 10}))


def test_expired(env):
    db, _ = env
    p = asyncio.run(orders.preview(db, {"ticker": "CRDO", "side": "buy", "amount": 10}))
    with db.lock, db.conn:
        db.conn.execute("UPDATE order_previews SET created_at=?", (time.time() - 999,))
    with pytest.raises(orders.OrderError, match="expired"):
        asyncio.run(orders.confirm(db, p["preview_id"]))


def test_follow_logs_and_places_stop(env, monkeypatch):
    db, sent = env
    p = asyncio.run(orders.preview(db, {"ticker": "CRDO", "side": "buy", "amount": 400, "stop_loss": 92}))
    asyncio.run(orders.confirm(db, p["preview_id"]))

    async def get(url, headers=None, params=None):
        if url.endswith("/orders/555"):
            raise net.HttpError(404, "gone")
        return Resp({"items": [{"order": {"id": 555, "status": "FILLED"}, "fill": {"price": 101.0, "quantity": 4.95}}]})
    monkeypatch.setattr(net, "get", get)
    asyncio.run(orders.follow(db))
    t = journal.all_trades(db, "real")
    assert t[0]["qty"] == 4.95 and t[0]["price"] == 101.0
    stop = sent[-1]
    assert stop[1].endswith("/orders/stop") and stop[2]["quantity"] == -4.95 and stop[2]["stopPrice"] == 92
    asyncio.run(orders.follow(db))  # done: nothing more
    assert len(journal.all_trades(db, "real")) == 1


def test_market_hours():
    assert orders._us_market_open(dt.datetime(2026, 12, 9, 15, 0, tzinfo=dt.timezone.utc))
    assert not orders._us_market_open(dt.datetime(2026, 12, 12, 15, 0, tzinfo=dt.timezone.utc))
