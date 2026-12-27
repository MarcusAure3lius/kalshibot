"""The AI bot, offline: the model and the market are stand-ins."""
import asyncio
import time

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from mind import agent, broker, calc, core, feeds, llm
from mind import web as mind_web


def event(close_in=40 * 60, yes_ask=0.50):
    return {"event": "E1", "kind": "1h", "close": time.time() + close_in,
            "strikes": [{"ticker": "E1-T100000", "strike": 100000.0, "yes_bid": yes_ask - 0.02,
                         "yes_ask": yes_ask, "no_bid": 1 - yes_ask, "no_ask": round(1.02 - yes_ask, 2)}]}


def book(yes_ask=0.50, size=500):
    """A fake order book: one level each side, 2 cents wide."""
    bids = {"yes": [(round(yes_ask - 0.02, 2), size)], "no": [(round(1 - yes_ask, 2), size)]}
    asks = {"yes": [(yes_ask, size)], "no": [(round(1.02 - yes_ask, 2), size)]}

    async def fake(session, ticker):
        return {"bids": bids, "asks": asks}

    return fake


def quantiles(mid):
    return [mid + d for d in (-800, -600, -300, 0, 300, 600, 800)]


def test_percentiles_become_probabilities():
    q = quantiles(100000)
    assert abs(calc.prob_above(q, 100000) - 0.5) < 0.01
    assert abs(calc.prob_above(q, 100600) - 0.10) < 0.01
    assert calc.prob_above(q, 90000) == 0.98 and calc.prob_above(q, 110000) == 0.02


def test_no_self_correction_until_enough_markets():
    few = [{"event": str(i), "model": 0.9, "market": 0.5, "y": 0} for i in range(10)]
    assert calc.learn(few)["trust"] == 0.5 and calc.learn(few)["a"] == 1.0


def test_trust_falls_when_the_market_forecasts_better():
    bad = [{"event": str(i), "model": 0.9 if i % 2 else 0.1, "market": 0.8 if i % 2 == 0 else 0.2,
            "y": 1 if i % 2 == 0 else 0} for i in range(200)]
    assert calc.learn(bad)["trust"] < 0.5


def test_limits(tmp_path, monkeypatch):
    monkeypatch.setattr(feeds, "book", book())
    m = core.Mind(str(tmp_path))
    m.configure({"order_style": "taker"})

    def buy():
        return asyncio.run(m.buy(None, event(), best, "test"))
    learned = calc.learn([])
    assert m.candidates(event(), quantiles(100000), learned) == []          # agrees with the market
    best = m.candidates(event(), quantiles(100700), learned)[0]
    assert best["side"] == "yes" and best["edge"] >= 0.04
    assert "Bought" in buy()
    assert m.state["open"][0]["cost"] <= 100 * 0.05 + 0.2
    assert m.candidates(event(), quantiles(100700), learned) == []          # one per market
    m.state["balance"] -= 20
    assert m.halted() and "loss limit" in buy()


def test_full_thought_buys_on_paper_and_logs_why(tmp_path, monkeypatch):
    async def fake_ask(self, session, system, prompt, schema=None, searches=0):
        self.on_cost(0.01)
        if schema is agent.FORECAST:
            assert "Kalshi" not in prompt and "0.50" not in prompt      # forecasters never see prices
            return dict(zip(calc.KEYS, quantiles(100700)), base_rate="b", reasoning="r")
        if schema is agent.DECISION:
            return {"reasoning": "why", "against": "but", "action": "buy", "pick": 0, "sell": []}
        return "notes"

    async def snap(session, kind):
        return 100000.0, "BTC-USD now: 100000"

    async def events(session):
        return {"1h": [event()], "1d": []}

    monkeypatch.setattr(llm.LLM, "ask", fake_ask)
    monkeypatch.setattr(feeds, "snapshot", snap)
    async def vol(session):
        return 0.0003

    monkeypatch.setattr(feeds, "events", events)
    monkeypatch.setattr(feeds, "minute_vol", vol)
    monkeypatch.setattr(feeds, "book", book())
    m = core.Mind(str(tmp_path))
    m.configure({"api_key": "k", "running": True, "hourly_every": 1, "order_style": "taker"})
    asyncio.run(m.step(None))
    assert len(m.state["open"]) == 1 and m.state["pending"]
    assert m.state["log"][-1]["why"] == "why" and m.spent_today() > 0
    before = m.spent_today()
    asyncio.run(m.step(None))                                             # same check is not repeated
    assert m.spent_today() == before

    async def result(session, ticker):
        return {"result": "yes", "expiration_value": "100900"}

    monkeypatch.setattr(feeds, "market", result)
    m.state["open"][0]["close"] = m.state["pending"][0]["close"] = time.time() - 200

    async def reflect(llm_, session, record):
        return "lesson"

    monkeypatch.setattr(agent, "reflect", reflect)
    asyncio.run(m.settle(None))
    assert not m.state["open"] and m.state["balance"] > 100 and m.state["lessons"] == ["lesson"]


def test_page_keeps_the_key_private_and_refuses_other_sites(tmp_path):
    async def go():
        app = web.Application()
        m = mind_web.setup(app, core.Mind(str(tmp_path)))
        app.on_startup.clear()
        async with TestClient(TestServer(app)) as c:
            body = {"action": "settings", "settings": {"api_key": "sk-secret"}}
            assert (await c.post("/api/mind", json=body)).status == 403
            assert (await c.post("/api/mind", json=body, headers={"X-Mind": "1"})).status == 200
            assert "sk-secret" not in await (await c.get("/api/mind")).text()
            assert (await c.get("/api/mind", headers={"Host": "evil.example"})).status == 403
            assert (await c.get("/mind")).status == 200
        assert m.cfg["api_key"] == "sk-secret"

    asyncio.run(go())


class FakeAccount:
    """Stands in for the Kalshi account."""

    def __init__(self):
        self.held, self.sent, self.fail, self.open_orders = 0, [], None, []

    async def cash(self, shard=None):
        return 100.0

    async def position(self, ticker):
        return self.held

    async def orders(self, ticker):
        return self.open_orders

    async def place(self, ticker, side, yes_price, count, tif, cid, post_only=False, reduce_only=False, expires=None):
        self.sent.append({"side": side, "price": yes_price, "count": count, "tif": tif, "reduce_only": reduce_only})
        if self.fail:
            raise self.fail
        if tif == "immediate_or_cancel":
            self.held += count if side == "bid" else -count
            return {"order_id": "o1", "fill_count": str(count), "average_fill_price": f"{yes_price:.4f}",
                    "average_fee_paid": "0.0100"}
        return {"order_id": "o1", "fill_count": "0"}

    async def order(self, order_id):
        return {"status": "executed", "fill_count_fp": str(self.sent[-1]["count"]), "maker_fees_dollars": "0"}


def live_bot(tmp_path, monkeypatch, style="taker", yes_ask=0.50):
    monkeypatch.setattr(feeds, "book", book(yes_ask))
    m = core.Mind(str(tmp_path))
    m.configure({"order_style": style, "kalshi_key_id": "k", "kalshi_private_key": "p", "max_position_pct": 0.25,
                 "kelly_part": 1.0})
    fake = FakeAccount()
    m.account = lambda session: fake
    m.cfg["live"] = True
    return m, fake


def pick(side="yes", p=0.70):
    return {"ticker": "E1-T100000", "strike": 100000.0, "side": side, "ask": 0.50, "p": p, "edge": 0.1}


def test_the_settings_form_cannot_turn_on_real_money(tmp_path):
    m = core.Mind(str(tmp_path))
    m.configure({"live": True})
    assert m.cfg["live"] is False


def test_live_order_stays_inside_the_dollar_limits_and_sells_reduce_only(tmp_path, monkeypatch):
    m, fake = live_bot(tmp_path, monkeypatch)
    assert "REAL" in asyncio.run(m.buy(None, event(), pick(), "why"))
    pos = m.state["open"][0]
    assert pos["live"] and pos["cost"] <= m.cfg["live_max_trade"] + 0.01 and m.state["balance"] == 100
    assert asyncio.run(m.sell(None, pos, "test"))
    assert fake.sent[-1]["side"] == "ask" and fake.sent[-1]["reduce_only"] and not m.state["open"]


def test_no_side_is_sent_in_yes_terms(tmp_path, monkeypatch):
    m, fake = live_bot(tmp_path, monkeypatch)
    asyncio.run(m.buy(None, event(), pick("no", 0.70), "why"))
    assert fake.sent[0]["side"] == "ask" and fake.sent[0]["price"] == 0.48      # buys NO at 0.52
    assert m.state["open"][0]["entry"] == 0.52


def test_live_refuses_a_market_you_already_hold(tmp_path, monkeypatch):
    m, fake = live_bot(tmp_path, monkeypatch)
    fake.held = 3
    assert "already" in asyncio.run(m.buy(None, event(), pick(), "why")) and not fake.sent


def test_unconfirmed_order_is_looked_up_not_resent(tmp_path, monkeypatch):
    m, fake = live_bot(tmp_path, monkeypatch, "maker")
    fake.fail = broker.BrokerError("timeout", unknown=True)
    assert "not confirmed" in asyncio.run(m.buy(None, event(), pick(), "why"))
    order = m.state["orders"][0]
    assert "Not bought" in asyncio.run(m.buy(None, event(), pick(), "why")) and len(fake.sent) == 1
    fake.open_orders = [{"client_order_id": order["cid"], "order_id": "o1"}]
    asyncio.run(m.check_order(None, order, None))
    assert len(fake.sent) == 1 and m.state["open"][0]["count"] == order["count"] and not m.state["orders"]


def test_live_daily_loss_stops_buying(tmp_path, monkeypatch):
    m, fake = live_bot(tmp_path, monkeypatch)
    m.state["settled"] = [{"live": True, "pnl": -5.0, "ended": time.time()}]
    assert "loss limit" in asyncio.run(m.buy(None, event(), pick(), "why")) and not fake.sent


def test_paper_resting_bid_fills_only_if_the_price_comes_to_it(tmp_path, monkeypatch):
    monkeypatch.setattr(feeds, "book", book())
    m = core.Mind(str(tmp_path))
    assert "Bidding" in asyncio.run(m.buy(None, event(), pick(), "why"))
    order = m.state["orders"][0]
    assert order["price"] == 0.49 and not m.state["open"]
    asyncio.run(m.check_order(None, order, {"asks": {"yes": [(0.50, 500)]}}))
    assert m.state["orders"]
    asyncio.run(m.check_order(None, order, {"asks": {"yes": [(0.49, 500)]}}))
    assert m.state["open"][0]["entry"] == 0.49


def test_broker_only_allows_its_short_list():
    a = broker.Account.__new__(broker.Account)
    try:
        asyncio.run(a._req("POST", "/portfolio/intra_exchange_instance_transfer"))
    except broker.BrokerError as e:
        assert "blocked" in str(e)
    else:
        raise AssertionError("not blocked")


def test_the_watcher_sells_what_is_overpriced_only_after_two_looks(tmp_path, monkeypatch):
    async def price(session):
        return 99000.0                       # well under the strike: YES is worth little

    async def vol(session):
        return 0.0003

    monkeypatch.setattr(feeds, "price", price)
    monkeypatch.setattr(feeds, "minute_vol", vol)
    monkeypatch.setattr(feeds, "book", book())
    m = core.Mind(str(tmp_path))
    m.configure({"order_style": "taker", "stop_loss": 0.95})
    fc = {"q": quantiles(100500), "spot": 100500.0, "t": time.time(), "close": time.time() + 2400, "vol": 0.0003}
    asyncio.run(m.buy(None, event(), pick(), "why", fc))
    asyncio.run(m.fast_check(None))
    assert m.state["open"]
    asyncio.run(m.fast_check(None))
    assert not m.state["open"] and m.state["settled"][-1]["how"] == "sold above our value"
