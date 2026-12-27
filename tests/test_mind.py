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


def idea(**over):
    return dict({"pick": 0, "setup": "momentum", "confidence": 0.9, "max_price": 0.6, "when": "now", "level": 0,
                 "wrong_if": "never", "wrong_level": 0, "reason": "because"}, **over)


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
            return dict(zip(calc.KEYS, quantiles(100700)), base_rate="b", reasoning="r", view="up")
        if schema is agent.TRADE:
            yes = int(prompt.split("] YES above")[0].rsplit("[", 1)[1])
            return {"view": "up", "reasoning": "why", "against": "but", "sell": [], "add": [],
                    "ideas": [idea(pick=yes)]}
        return "notes"

    async def snap(session, kind):
        return 100000.0, "BTC-USD now: 100000"

    async def events(session):
        return {"1h": [event(48 * 60)], "1d": []}

    monkeypatch.setattr(llm.LLM, "ask", fake_ask)
    monkeypatch.setattr(feeds, "snapshot", snap)

    async def rows(session, kind):
        return [], 36

    async def opts(session, spot, close):
        return {"expiry": close, "smile": [[95000, 0.5], [100700, 0.5], [105000, 0.5]]}
    monkeypatch.setattr(feeds, "regime_candles", rows)
    monkeypatch.setattr(feeds, "options", opts)
    async def vol(session):
        return 0.0003

    async def price(session):
        return 100000.0

    monkeypatch.setattr(feeds, "price", price)
    monkeypatch.setattr(feeds, "events", events)
    monkeypatch.setattr(feeds, "minute_vol", vol)
    monkeypatch.setattr(feeds, "book", book())
    m = core.Mind(str(tmp_path))
    m.configure({"api_key": "k", "running": True, "hourly_every": 1, "order_style": "taker"})
    asyncio.run(m.step(None))
    assert len(m.state["open"]) == 1 and m.state["pending"]
    assert any(e.get("why") == "why" for e in m.state["log"]) and m.spent_today() > 0
    assert m.state["open"][0]["setup"] == "momentum" and not m.state["plans"]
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
    m.configure({"order_style": "maker"})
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
    m.configure({"order_style": "taker"})
    fc = {"q": quantiles(100500), "spot": 100500.0, "t": time.time(), "close": time.time() + 2400, "vol": 0.0003}
    asyncio.run(m.buy(None, event(), pick(), "why", fc))
    asyncio.run(m.fast_check(None))
    assert m.state["open"]
    asyncio.run(m.fast_check(None))
    assert not m.state["open"] and m.state["settled"][-1]["how"] == "sold above our value"


def test_options_give_odds_for_each_strike():
    smile = [[45000, 0.6], [50000, 0.5], [55000, 0.6]]
    at = calc.option_prob(smile, 50000, 50000, 86400)
    assert 0.4 < at < 0.6
    assert calc.option_prob(smile, 50000, 48000, 86400) > at > calc.option_prob(smile, 50000, 52000, 86400)
    assert calc.option_prob(None, 50000, 50000, 86400) is None


def test_options_use_the_nearest_expiry_with_time_left():
    from mind import feeds
    now = feeds.ts("2026-12-27T18:00:00Z")
    rows = [{"instrument_name": f"BTC-{day}-{k}-C", "mark_iv": iv}
            for day, iv in (("28DEC26", 50), ("8JAN27", 70)) for k in (48000, 50000, 52000)]
    got = feeds.parse_options(rows, 50000, now + 3600, now)
    assert got["expiry"] == feeds.ts("2026-12-28T08:00:00Z") and got["smile"][0] == [48000.0, 0.5]


def test_market_type():
    def rows(closes):
        return [[i, c, c, c, c, 1] for i, c in enumerate(closes)]
    flat = [100 + (i % 2) * 0.1 for i in range(100)]
    assert calc.regime(rows(flat), 20) == "choppy"
    assert calc.regime(rows(flat[:80] + [100 + i * 0.1 for i in range(20)]), 20) == "trending up"
    assert calc.regime(rows(flat[:80] + [100 + (i % 2) for i in range(20)]), 20) == "jumpy"


def test_main_bot_kalshi_key_is_used_but_never_copied(tmp_path):
    m = core.Mind(str(tmp_path / "data"))
    m.home = str(tmp_path)
    assert m.kalshi_keys() == ("", "")
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys" / "kalshi_private_key.pem").write_text("PRIVATE")
    (tmp_path / "settings.json").write_text('{"KALSHI_KEY_ID": "abc"}')
    assert m.kalshi_keys() == ("abc", "PRIVATE")
    m.configure({"min_edge": 0.05})
    assert "PRIVATE" not in (tmp_path / "data" / "settings.json").read_text()
    assert m.view()["main_bot_key"] and "PRIVATE" not in str(m.view())
    assert m.cfg["live"] is False


def test_options_count_less_near_the_close(tmp_path):
    m = core.Mind(str(tmp_path))
    smile = [[95000, 0.6], [100000, 0.6], [105000, 0.6]]
    learned = calc.learn([])
    ai = calc.calibrate(calc.prob_above(quantiles(100000), 100500), learned)

    def pull(seconds):
        p, opt = m.model_prob(quantiles(100000), 100500, 100000, seconds, smile, learned)
        return (p - ai) / (opt - ai)
    assert abs(pull(24 * 3600) - 0.33) < 1e-6 and pull(3600) < 0.03


def plan(m, **over):
    ev = event()
    fc = {"q": quantiles(100700), "spot": 100000.0, "t": time.time(), "close": ev["close"], "vol": 0.0003}
    m.state["plans"] = [dict(idea(**over), ticker="E1-T100000", strike=100000.0, side="yes", lean=0.1, live=False,
                             event="E1", kind="1h", close=ev["close"], shard=2, fc=fc)]


def run(m, spot):
    asyncio.run(m.run_plans(None, spot, 0.0003, calc.learn([])))


def test_a_waiting_idea_buys_only_when_its_level_and_price_are_met(tmp_path, monkeypatch):
    monkeypatch.setattr(feeds, "book", book())
    m = core.Mind(str(tmp_path))
    plan(m, when="btc_above", level=100200)
    run(m, 100000)
    assert m.state["plans"] and not m.state["open"]                  # level not reached
    plan(m, when="btc_above", level=100200, max_price=0.3)
    run(m, 100300)
    assert m.state["plans"] and not m.state["open"]                  # too dear
    plan(m, when="btc_above", level=100200)
    run(m, 100300)
    assert m.state["open"] and not m.state["plans"]


def test_a_disproven_idea_is_dropped_and_a_held_one_sold(tmp_path, monkeypatch):
    async def price(session):
        return 99000.0

    async def vol(session):
        return 0.0003
    monkeypatch.setattr(feeds, "price", price)
    monkeypatch.setattr(feeds, "minute_vol", vol)
    monkeypatch.setattr(feeds, "book", book())
    m = core.Mind(str(tmp_path))
    plan(m, wrong_if="btc_below", wrong_level=99500)
    run(m, 99000)
    assert not m.state["plans"] and not m.state["open"]
    asyncio.run(m.buy(None, event(), dict(pick(), wrong_if="btc_below", wrong_level=99500), "why"))
    asyncio.run(m.fast_check(None))
    asyncio.run(m.fast_check(None))
    assert not m.state["open"] and m.state["settled"][-1]["how"] == "sold, the idea was proven wrong"


def test_it_can_add_once_to_a_position(tmp_path, monkeypatch):
    m, fake = live_bot(tmp_path, monkeypatch)
    m.configure({"live_max_trade": 2, "live_max_open_dollars": 10})
    asyncio.run(m.buy(None, event(), pick(), "why"))
    first = m.state["open"][0]["count"]
    assert "REAL" in asyncio.run(m.buy(None, event(), pick(), "why", add=True))
    assert len(m.state["open"]) == 1 and m.state["open"][0]["count"] > first and fake.held == m.state["open"][0]["count"]
    assert "Not added" in asyncio.run(m.buy(None, event(), pick(), "why", add=True))


def test_check_in_can_change_its_mind(tmp_path, monkeypatch):
    async def fake_ask(self, session, system, prompt, schema=None, searches=0):
        return {"view": "turned down", "reasoning": "r", "against": "a", "ideas": [], "sell": ["1"], "add": []}

    async def snap(session, kind):
        return 100000.0, "BTC-USD now: 100000"

    ev = event()

    async def events(session):
        return {"1h": [ev], "1d": []}

    async def price(session):
        return 100000.0

    async def vol(session):
        return 0.0003
    for name, fn in (("snapshot", snap), ("events", events), ("price", price), ("minute_vol", vol), ("book", book())):
        monkeypatch.setattr(feeds, name, fn)
    monkeypatch.setattr(llm.LLM, "ask", fake_ask)
    m = core.Mind(str(tmp_path))
    m.configure({"api_key": "k", "running": True, "trade_1h": False, "trade_1d": False})
    asyncio.run(m.buy(None, ev, pick(), "why"))
    fc = {"q": quantiles(100000), "spot": 100000.0, "t": time.time(), "close": ev["close"], "vol": 0.0003}
    m.state["watching"]["E1"] = {"kind": "1h", "close": ev["close"], "fc": fc, "notes": "n", "view": "up", "last": 0}
    asyncio.run(m.step(None))
    assert not m.state["open"] and m.state["watching"]["E1"]["view"] == "turned down"
