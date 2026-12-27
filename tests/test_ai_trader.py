"""The Bitcoin AI bot, offline: the exchange and the model are stand-ins that can be told to fail."""
import asyncio
import dataclasses
import json
import os
import sys
import time

import pytest

for lib in ("ccxt", "pandas", "ta", "dotenv", "requests", "cryptography"):
    pytest.importorskip(lib)            # the updater runs these tests before new libraries are installed
import ccxt  # noqa: E402

FOLDER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ai_trader")
NAMES = ("config", "risk_engine", "data_fetcher", "ai_agent", "execution_engine", "main", "backtester",
         "kalshi_client", "kalshi_engine")
_before = {n: sys.modules.pop(n, None) for n in NAMES}          # the main bot has a config.py too
sys.path.insert(0, FOLDER)
import ai_agent  # noqa: E402
import backtester  # noqa: E402
import config  # noqa: E402
import data_fetcher  # noqa: E402
import execution_engine as ee  # noqa: E402
import kalshi_client  # noqa: E402
import kalshi_engine  # noqa: E402
import main as bot_main  # noqa: E402
import risk_engine as risk  # noqa: E402
sys.path.remove(FOLDER)
for _n in NAMES:
    sys.modules.pop(_n, None)
    if _before[_n]:
        sys.modules[_n] = _before[_n]


def settings(tmp_path, **over):
    over = {"maker_fee": 0.0002, "taker_fee": 0.0005, **over}
    values = {"TRADE_STYLE": over.pop("style", "careful"), "EXCHANGE": over.pop("exchange", "kraken")}
    return dataclasses.replace(config.load(values), db_path=str(tmp_path / "t.db"), entry_timeout=0.05, **over)


def decision(action="BUY", **over):
    return dict({"market_regime": "TRENDING_UP", "confidence_score": 0.9, "action": action,
                 "suggested_stop_atr_multiplier": 1.5, "suggested_target_rr_ratio": 2.5, "key_risk_factors": ["x"],
                 "reasoning": "r"}, **over)


class Prices:
    def __init__(self, price=50000.0):
        self.price, self.rows = price, []

    def ticker(self):
        return self.price - 0.5, self.price + 0.5

    def candles(self, tf, limit, since=None):
        return data_fetcher.frame(self.rows)

    def book(self):
        b, a = self.ticker()
        return {"bid": b, "ask": a, "spread": (a - b) / self.price, "imbalance": 0, "ask_to_bid": 1}

    def snapshot(self):
        return {"price": self.price, "structure_1h": {"atr": 400.0, "atr_pct": 0.008}}


class FakeExchange:
    """A Kraken-like spot account, seen through the ccxt methods the bot uses."""

    def __init__(self, prices):
        self.p, self.orders, self.btc, self.usd, self.n = prices, {}, 0.0, 10000.0, 0
        self.fail_stops = self.lose_reply = 0
        self.instant = True

    def load_markets(self):
        pass

    def market(self, s):
        return {"base": "BTC", "quote": "USDT", "limits": {"amount": {"min": 0.0001}, "cost": {"min": 1}}}

    def amount_to_precision(self, s, x):
        return str(int(x * 1e8 + 0.001) / 1e8)

    def price_to_precision(self, s, x):
        return str(round(x, 1))

    def fetch_trading_fee(self, s):
        return {"maker": 0.0002, "taker": 0.0005}

    def fetch_balance(self):
        return {"total": {"BTC": self.btc, "USDT": self.usd}, "free": {}}

    def create_order(self, symbol, kind, side, amount, price, params):
        stop = params.get("stopLossPrice")
        if stop and self.fail_stops:
            self.fail_stops -= 1
            raise ccxt.InvalidOrder("no stop for you")
        if any(o["clientOrderId"] == params["clientOrderId"] for o in self.orders.values()):
            raise ccxt.InvalidOrder("duplicate id")
        self.n += 1
        o = {"id": f"o{self.n}", "clientOrderId": params["clientOrderId"], "status": "open", "filled": 0.0,
             "amount": amount, "side": side, "stop": stop, "average": None}
        self.orders[o["id"]] = o
        if not stop and (kind == "market" or self.instant):
            self.fill(o, price or self.p.price)
        if self.lose_reply:
            self.lose_reply -= 1
            raise ccxt.RequestTimeout("lost")
        return dict(o)

    def fill(self, o, price):
        s = 1 if o["side"] == "buy" else -1
        self.btc = round(self.btc + s * o["amount"], 10)
        self.usd -= s * o["amount"] * price
        assert self.btc > -1e-9, "sold more than it had"
        o.update(status="closed", filled=o["amount"], average=price)

    def tick(self, price):
        self.p.price = price
        for o in self.orders.values():
            if o["status"] == "open" and o["stop"] and price <= o["stop"]:
                self.fill(o, price)

    def fetch_order(self, oid, symbol):
        return dict(self.orders[oid])

    def fetch_open_orders(self, *a):
        return [dict(o) for o in self.orders.values() if o["status"] == "open"]

    def fetch_closed_orders(self, *a):
        return [dict(o) for o in self.orders.values() if o["status"] != "open"]

    def cancel_order(self, oid, symbol, params=None):
        if self.orders[oid]["status"] != "open":
            raise ccxt.OrderNotFound(oid)
        self.orders[oid]["status"] = "canceled"

    def stops(self):
        return [o for o in self.orders.values() if o["status"] == "open" and o["stop"]]


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(ee.time, "sleep", lambda s: None)
    monkeypatch.setattr(ee, "notify", lambda cfg, text: None)


def live(tmp_path):
    prices = Prices()
    ex = FakeExchange(prices)
    cfg = settings(tmp_path, paper=False)
    store = ee.Store(cfg.db_path, "live")
    return ex, ee.ExecutionEngine(cfg, store, ee.LiveBroker(cfg, ex), prices, sleep=lambda s: None)


def plan(cfg, action="BUY", equity=10000):
    p = risk.evaluate(decision(action), 50000, 400, 0.0001, equity, cfg, min_amount=0.0001)
    assert p.approved, p.reasons
    return p


# ---- settings
def test_only_the_word_false_trades_real_money():
    assert config.load({}).paper and config.load({"PAPER_TRADING": "TRUE"}).paper
    for bad in ("0", "no", "flase"):
        with pytest.raises(config.ConfigError):
            config.load({"PAPER_TRADING": bad})
    with pytest.raises(config.ConfigError, match="EXCHANGE_API_KEY"):
        config.load({"PAPER_TRADING": "False", "EXCHANGE": "kraken"})
    with pytest.raises(config.ConfigError, match="Kalshi API key"):
        config.load({"PAPER_TRADING": "False"})
    c = config.load({"PAPER_TRADING": "False", "EXCHANGE": "kraken", "EXCHANGE_API_KEY": "kk", "EXCHANGE_API_SECRET": "topsecret"})
    assert not c.paper and "topsecret" not in repr(c)


# ---- risk
def test_risk_blocks_even_a_certain_ai(tmp_path):
    cfg = settings(tmp_path)
    sure = decision(confidence_score=0.99)

    def reasons(d=sure, spread=0.0001, c=cfg, **k):
        p = risk.evaluate(d, 50000, 400, spread, 10000, c, **k)
        return p.approved, " ".join(p.reasons)
    assert reasons()[0]
    assert "Spread" in reasons(spread=0.0006)[1]
    assert "already open" in reasons(position_open=True)[1]
    assert "Kill switch" in reasons(halted=True)[1]
    assert "round-trip fees" in reasons(c=dataclasses.replace(cfg, maker_fee=0.004, taker_fee=0.008))[1]
    assert "shorting" in reasons(decision("SELL"))[1]
    assert not reasons(decision("WAIT"))[0]


def test_size_never_risks_more_than_the_limit(tmp_path):
    p = plan(settings(tmp_path))
    assert p.risk <= 100.0001 and p.amount * p.entry <= 9500.01


def test_kill_switch_lasts_24_hours(tmp_path):
    cfg, t = settings(tmp_path), 86400 * 20000 + 3600.0
    s, hit = risk.update_kill_switch(None, 1000, t, cfg)
    s, hit = risk.update_kill_switch(s, 951, t + 60, cfg)
    assert not hit
    s, hit = risk.update_kill_switch(s, 950, t + 120, cfg)
    assert hit and risk.halted(s, t + 86000) and not risk.halted(s, t + 86600)


# ---- AI
def test_bad_answers_become_wait(tmp_path):
    good = json.dumps(decision())
    assert ai_agent.validate(good)["action"] == "BUY"
    bad = ["not json", "[]", json.dumps(decision("HOLD")), json.dumps(decision(confidence_score=1.5)),
           json.dumps(decision(suggested_stop_atr_multiplier=0)), json.dumps(dict(decision(), extra=1)),
           json.dumps(decision(confidence_score=float("nan")))]
    agent = ai_agent.AIAgent(settings(tmp_path, ai_key="sk-secret"))
    snap = {"structure_1h": {"atr_pct": 0.006}}
    for text in bad:
        agent._anthropic = lambda prompt, text=text: text
        assert agent.decide(snap)[0]["action"] == "WAIT"

    def boom(prompt):
        raise RuntimeError("bad key sk-secret")
    agent._anthropic = boom
    d, _ = agent.decide(snap)
    assert d["action"] == "WAIT" and "sk-secret" not in d["reasoning"]


# ---- real orders, against the fake exchange
def test_entry_puts_a_stop_on_every_part(tmp_path):
    ex, eng = live(tmp_path)
    assert "Opened" in eng.open_trade(plan(eng.cfg))
    assert len(ex.stops()) == 2 and abs(sum(o["amount"] for o in ex.stops()) - ex.btc) < 1e-7


def test_half_off_at_1_5r_then_breakeven(tmp_path):
    ex, eng = live(tmp_path)
    eng.open_trade(plan(eng.cfg))
    entry, start = eng.pos["entry"], ex.btc
    ex.tick(entry + 1.5 * 600 + 2)
    eng.manage()
    assert abs(ex.btc - start / 2) < 1e-6 and [o["stop"] for o in ex.stops()] == [round(entry, 1)]
    ex.tick(entry - 5)
    eng.manage()
    assert eng.pos is None and ex.btc < 1e-6 and not ex.stops()
    row = eng.store.db.execute("SELECT pnl FROM positions WHERE status='closed'").fetchone()
    assert row[0] > 0


def test_no_stop_means_no_position(tmp_path):
    ex, eng = live(tmp_path)
    ex.fail_stops = 99
    eng.open_trade(plan(eng.cfg))
    assert eng.pos is None and ex.btc < 1e-6


def test_a_lost_reply_never_buys_twice(tmp_path):
    ex, eng = live(tmp_path)
    ex.lose_reply = 1
    p = plan(eng.cfg)
    eng.open_trade(p)
    assert abs(ex.btc - p.amount) < 1e-6 and len(ex.stops()) == 2


def test_a_lost_reply_never_sells_twice(tmp_path):
    ex, eng = live(tmp_path)
    eng.open_trade(plan(eng.cfg))
    ex.lose_reply = 1
    ex.tick(eng.pos["target"] + 10)
    for _ in range(3):
        eng.manage()
    assert eng.pos is None and ex.btc < 1e-6 and not ex.stops()


def test_restart_in_the_middle_of_an_entry(tmp_path):
    ex, eng = live(tmp_path)
    p = plan(eng.cfg)

    def die(*a):
        raise KeyboardInterrupt
    eng._opened = die
    with pytest.raises(KeyboardInterrupt):
        eng.open_trade(p)
    again = ee.ExecutionEngine(eng.cfg, eng.store, eng.broker, eng.data, sleep=lambda s: None)
    assert "already open" in again.reconcile() and len(ex.stops()) == 2


def test_a_missing_stop_is_put_back_and_a_hand_closed_trade_is_dropped(tmp_path):
    ex, eng = live(tmp_path)
    eng.open_trade(plan(eng.cfg))
    ex.cancel_order(ex.stops()[0]["id"], "")
    eng.manage()
    assert len(ex.stops()) == 2
    for o in ex.stops():
        ex.cancel_order(o["id"], "")
    ex.btc = 0.0
    eng.manage()
    assert eng.pos is None and not ex.stops()


def test_unfilled_entry_is_cancelled_and_your_own_btc_is_left_alone(tmp_path):
    ex, eng = live(tmp_path)
    ex.instant = False
    eng.cfg = dataclasses.replace(eng.cfg, entry_fallback="skip")
    assert "Not traded" in eng.open_trade(plan(eng.cfg)) and not ex.fetch_open_orders() and eng.pos is None
    ex.btc = 0.5
    assert "didn't buy" in eng.reconcile()


# ---- what is really sent to the exchanges
@pytest.mark.parametrize("name", ["kraken", "coinbase"])
def test_order_formats(name, tmp_path):
    ex = getattr(ccxt, name)({"apiKey": "k", "secret": "cw=="})
    base = {"id": "BTC-USDT", "symbol": "BTC/USDT", "base": "BTC", "quote": "USDT", "baseId": "BTC", "quoteId": "USDT",
            "spot": True, "type": "spot", "active": True, "precision": {"amount": 1e-8, "price": 0.1},
            "limits": {"amount": {"min": 0.0001}, "cost": {"min": 1}}}
    ex.set_markets([ex.extend(ex.default_market() if hasattr(ex, "default_market") else {}, base)])
    sent = []

    def capture(request, *a):
        sent.append(request)
        return {"success": True, "success_response": {"order_id": "1"}, "result": {"txid": ["1"], "descr": {}}}
    ex.privatePostAddOrder = ex.private_post_addorder = capture
    ex.v3PrivatePostBrokerageOrders = capture
    ex.submit_brokerage_order = lambda request, params: capture({**request, **params})
    b = ee.LiveBroker(settings(tmp_path, paper=False, exchange=name), ex)
    try:
        b.protect("btcai123456789abc", "sell", 0.01, 49000, 52000)
    except Exception:
        if not sent:
            raise
    got = json.dumps(sent[0])
    assert "btcai123456789abc" in got and "49000" in got
    if name == "coinbase":
        cfg = sent[0]["order_configuration"]
        assert list(cfg) == ["trigger_bracket_gtc"] and cfg["trigger_bracket_gtc"]["limit_price"] == "52000"
    else:
        assert sent[0]["ordertype"] == "stop-loss"


# ---- paper
def paper(tmp_path, **over):
    cfg, prices = settings(tmp_path, **over), Prices()
    store = ee.Store(cfg.db_path, "paper")
    return prices, ee.ExecutionEngine(cfg, store, ee.PaperBroker(cfg, store, prices), prices, sleep=lambda s: None)


def test_paper_trade_wins_and_loses_the_right_amount(tmp_path):
    prices, eng = paper(tmp_path)
    eng.open_trade(plan(eng.cfg, equity=1000))
    assert eng.pos["status"] == "open"
    prices.price = eng.pos["stop"] - 1
    eng.manage()
    assert eng.pos is None and 986 < eng.broker.equity(prices.price) < 1000


def test_paper_stop_counts_while_the_bot_was_off(tmp_path):
    prices, eng = paper(tmp_path)
    eng.open_trade(plan(eng.cfg, equity=1000))
    eng.broker.s["seen"] -= 600
    for o in eng.broker.s["orders"].values():
        o["t"] -= 700
    t = (time.time() - 300) * 1000
    prices.rows = [[t, 50000, 52000, 49000, 50000, 1]]               # touched both: the stop is assumed
    eng.manage()
    assert eng.pos is None and eng.broker.equity(prices.price) < 1000


def test_paper_short(tmp_path):
    prices, eng = paper(tmp_path, market_type="swap")
    eng.open_trade(plan(eng.cfg, "SELL", 1000))
    prices.price = eng.pos["target"] - 1
    eng.manage()
    assert eng.pos is None and eng.broker.equity(prices.price) > 1010 and abs(eng.broker.held()) < 1e-9


# ---- the loop
def test_a_cycle_records_everything_and_the_kill_switch_stops_the_ai(tmp_path):
    cfg, prices = settings(tmp_path, entry_fallback="taker"), Prices()

    class Agent:
        asked = 0

        def decide(self, snap):
            self.asked += 1
            return decision(), "raw"
    b = bot_main.Bot(cfg, data=prices, agent=Agent())
    b.engine.sleep = lambda s: None
    assert "Opened" in b.cycle()
    assert "already open" in b.cycle()
    assert b.store.db.execute("SELECT count(*) FROM decisions").fetchone()[0] == 2
    a = b.store.get("account")
    assert a["btc"] > 0 and abs(a["cash"] + a["btc"] * a["price"] - b.broker.equity(a["price"])) < 0.01
    b.broker.s["quote"] -= 100
    assert "Kill switch" in b.cycle() and b.agent.asked == 2


def test_wakes_five_seconds_after_the_hour():
    assert bot_main.next_wake(7200) == 7205 and bot_main.next_wake(7205) == 10805


def test_backtest_uses_the_risk_rules():
    import numpy as np
    n = 3000
    close = 50000 + np.cumsum(np.random.default_rng(1).normal(5, 150, n))
    rows = [[i * 3600_000, c, c + 120, c - 120, c, 10 + i % 7] for i, c in enumerate(close)]
    d = backtester.prepare(data_fetcher.frame(rows))
    cfg = dataclasses.replace(config.load({}), maker_fee=0.0002, taker_fee=0.0005)
    trades, curve, equity, _ = backtester.simulate(d, dict(stop=2, rr=3, volume=0), cfg, 1500)
    assert trades and abs(curve[-1] - equity) < 1e-6
    assert min(t["r"] for t in trades) > -1.6
    dear = dataclasses.replace(cfg, maker_fee=0.02, taker_fee=0.02)
    assert not backtester.simulate(d, dict(stop=2, rr=3, volume=0), dear, 1500)[0]


# ---- the page
def test_page(tmp_path):
    import trader_page
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    async def go():
        app = web.Application()
        r = trader_page.setup(app, trader_page.Runner(str(tmp_path)))
        r.ensure_env()
        r.set_value("EXCHANGE", "kraken")               # this test is about the ccxt exchange-key flow
        async with TestClient(TestServer(app)) as c:
            body = {"action": "ai_key", "key": "sk-ant-secret"}
            assert (await c.post("/api/trader", json=body)).status == 403
            assert (await (await c.post("/api/trader", json=body, headers={"X-Trader": "1"})).json())["ok"]
            bad = {"action": "ai_key", "key": "x\nPAPER_TRADING=False"}
            assert not (await (await c.post("/api/trader", json=bad, headers={"X-Trader": "1"})).json())["ok"]
            async def do(**b):
                return await (await c.post("/api/trader", json=b, headers={"X-Trader": "1"})).json()
            live = dict(action="live_settings", exchange="kraken", symbol="BTC/USD", most=25)
            assert "confirmation" in (await do(action="start", mode="live"))["error"]
            assert "exchange key" in (await do(action="start", mode="live", confirm="REAL"))["error"]
            assert not (await do(**dict(live, key="onlyhalf")))["ok"] and not (await do(**dict(live, most=1)))["ok"]
            assert (await do(**dict(live, key="kk/1+2", secret="topsecret==")))["ok"]
            assert "topsecret" not in await (await c.get("/api/trader?mode=live")).text()
            assert not r.running() and r.values()["PAPER_TRADING"] == "True"
            text = await (await c.get("/api/trader")).text()
            assert "sk-ant-secret" not in text and '"mode": "paper"' in text and '"has_key": true' in text
            assert (await c.get("/api/trader", headers={"Host": "evil.example"})).status == 403
            assert (await c.get("/trader")).status == 200
        assert r.values()["ANTHROPIC_API_KEY"] == "sk-ant-secret"
        saved = config.load({**config.dotenv_values(r.env), "PAPER_TRADING": "False"})
        assert (saved.api_key, saved.api_secret, saved.max_dollars, saved.symbol) == ("kk/1+2", "topsecret==", 25, "BTC/USD")
        assert config.load(config.dotenv_values(r.env)).paper
        r.set_value("EXCHANGE_API_SECRET", "-----BEGIN EC PRIVATE KEY-----\nab+/=\n-----END EC PRIVATE KEY-----\n")
        assert config.load(config.dotenv_values(r.env)).api_secret.splitlines()[1] == "ab+/="
    asyncio.run(go())


def test_trading_often_by_default_keeps_the_safety_limits(tmp_path):
    cfg = config.load({"MIN_CONFIDENCE": "0.6", "MIN_REWARD_TO_FEES": "3"})       # an older settings file
    assert cfg.style == "often" and cfg.min_confidence == 0.4 and cfg.min_reward_to_fees == 1
    d = decision(confidence_score=0.45, suggested_stop_atr_multiplier=1.0)
    ok = risk.evaluate(d, 50000, 300, 0.0001, 1000, cfg)
    assert ok.approved and ok.risk <= 10.0001
    for blocked in ({"halted": True}, {"position_open": True}):
        assert not risk.evaluate(d, 50000, 300, 0.0001, 1000, cfg, **blocked).approved
    assert not risk.evaluate(d, 50000, 300, 0.0006, 1000, cfg).approved
    often = ai_agent.system_prompt(cfg)
    assert "DEFAULT TO INACTION" not in often and "2. REGIME FIRST" in often and '"action"' in often
    careful = config.load({"TRADE_STYLE": "careful"})
    assert ai_agent.system_prompt(careful) == ai_agent.SYSTEM and careful.min_confidence == 0.6
    assert "lean_by_rules" not in ai_agent.build_prompt({"structure_1h": {"atr_pct": 0.006}, "lean_by_rules": "BUY"}, careful)


def test_charts_reuse_prices_and_survive_a_bad_moment(monkeypatch):
    import trader_page

    class Ex:
        calls, down = 0, False

        def __init__(self, options):
            self.session = type("S", (), {})()

        def fetch_ticker(self, s):
            Ex.calls += 1
            if Ex.down:
                raise ccxt.NetworkError("down")
            return {"last": 50000}

        def fetch_ohlcv(self, s, tf, since, limit):
            Ex.calls += 1
            return [[since + 1000, 1, 2, 0.5, 1.5, 9]]
    monkeypatch.setattr(ccxt, "kraken", Ex)
    c = trader_page.Charts()
    assert c.load("kraken", "BTC/USDT")["price"] == 50000 and Ex.calls == 3
    c.load("kraken", "BTC/USDT")
    assert Ex.calls == 3
    Ex.down, c.cache["price"] = True, (0, 49000)
    assert c.load("kraken", "BTC/USDT")["price"] == 49000


def test_real_trades_stay_under_the_dollar_limit():
    cfg = config.load({"PAPER_TRADING": "False", "EXCHANGE": "kraken", "EXCHANGE_API_KEY": "k", "EXCHANGE_API_SECRET": "s", "LIVE_MAX_DOLLARS": "25"})
    p = risk.evaluate(decision(suggested_stop_atr_multiplier=1.0), 50000, 300, 0.0001, 5000, cfg)
    assert p.approved and p.amount * p.entry <= 25.0001


def test_paper_cannot_start_over_an_open_real_trade(tmp_path):
    import trader_page
    r = trader_page.Runner(str(tmp_path))
    r.ensure_env()
    s = ee.Store(os.path.join(str(tmp_path), "bot_state.db"), "live")
    s.save_position({"id": "x", "status": "open", "side": "long", "opened": 1, "legs": []})
    s.db.close()
    with pytest.raises(ValueError, match="real trade"):
        r.start("paper")


# ==================================================================================
# ---- Kalshi: the bot trades Kalshi's hourly BTC ladder instead of spot Bitcoin
# ==================================================================================
from datetime import datetime, timezone  # noqa: E402


def _iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


class FakeKalshi:
    """A read-only-by-default stand-in for kalshi_client.KalshiClient."""

    def __init__(self, strike=50000.0, close_in=1800, yes_bid=0.55, yes_ask=0.60):
        self.strike, self.close_in = strike, close_in
        self.book = {"yes_bid": yes_bid, "yes_ask": yes_ask, "no_bid": round(1 - yes_ask, 4), "no_ask": round(1 - yes_bid, 4)}
        self.placed, self.closed, self.result_value, self.balance_value = [], [], (None, None), 1000.0

    def open_hourly_events(self):
        return [{"event_ticker": "KXBTCD-TEST"}]

    def markets(self, event_ticker):
        return [{"ticker": "KXBTCD-TEST-T49999", "close_time": _iso(time.time() + self.close_in),
                 "floor_strike": str(self.strike), "status": "active"}]

    def orderbook(self, ticker, depth=10):
        return dict(self.book)

    def balance(self):
        return self.balance_value

    def positions(self, ticker=None):
        return []

    def result(self, ticker):
        return self.result_value

    def place(self, ticker, side, price, count, tif="immediate_or_cancel", client_id=None):
        self.placed.append((side, price, count))
        if price < self.book[f"{side}_ask"]:
            return {"fill_count": 0}
        avg_yes = price if side == "yes" else round(1 - price, 4)
        return {"fill_count": count, "average_fill_price": avg_yes}

    def close(self, ticker, side, price, count, tif="immediate_or_cancel", client_id=None):
        self.closed.append((side, price, count))
        return {"fill_count": count, "average_fill_price": price if side == "yes" else round(1 - price, 4)}


def test_kalshi_checks_and_plan_require_real_edge():
    cfg = dataclasses.replace(config.load({"EXCHANGE": "kalshi", "TRADE_STYLE": "careful"}), db_path=":memory:")
    book = {"yes_bid": 0.55, "yes_ask": 0.58, "no_bid": 0.42, "no_ask": 0.45}
    confident = decision(action="BUY", confidence_score=0.9)
    checks = risk.kalshi_checks(confident, book, 400.0, 50000.0, 5000, cfg)
    assert checks and all(c["ok"] for c in checks)
    plan = risk.evaluate_kalshi(confident, book, 400.0, 50000.0, 5000, cfg)
    assert plan.approved and plan.side == "yes" and plan.count >= 1 and 0 < plan.contract_price < 1 and plan.edge > 0
    weak = decision(action="BUY", confidence_score=0.5)                  # under both the floor and the edge needed
    assert not risk.evaluate_kalshi(weak, book, 400.0, 50000.0, 5000, cfg).approved
    waiting = decision(action="WAIT")
    assert risk.evaluate_kalshi(waiting, book, 400.0, 50000.0, 5000, cfg).reasons == ["The AI chose to wait this hour."]
    assert not risk.evaluate_kalshi(confident, book, 400.0, 50000.0, 5000, cfg, position_open=True).approved
    assert not risk.evaluate_kalshi(confident, book, 400.0, 50000.0, 5000, cfg, halted=True).approved
    assert risk.evaluate_kalshi(confident, None, 400.0, 50000.0, 5000, cfg).reasons   # no market open right now


def test_kalshi_fee_is_a_true_quadratic_schedule():
    assert risk.kalshi_fee(0, 0.5) == 0
    assert risk.kalshi_fee(10, 0.5) > risk.kalshi_fee(10, 0.9) > 0   # fee peaks at a 50-50 price


def test_kalshi_client_safety_list():
    assert kalshi_client._request_allowed("GET", "/events")
    assert kalshi_client._request_allowed("POST", "/portfolio/events/orders")
    assert not kalshi_client._request_allowed("POST", "/portfolio/intra_exchange_instance_transfer")
    assert not kalshi_client._request_allowed("GET", "/portfolio/withdrawals")
    c = kalshi_client.KalshiClient(key_id="", key_path="/does/not/exist")
    assert c.key is None
    with pytest.raises(kalshi_client.KalshiError, match="no_key"):
        c.balance()


def test_has_saved_key_reads_settings_and_the_key_file(tmp_path, monkeypatch):
    monkeypatch.setattr(kalshi_client, "SETTINGS_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setattr(kalshi_client, "KEY_FILE", str(tmp_path / "keys" / "k.pem"))
    assert not kalshi_client.has_saved_key()
    (tmp_path / "settings.json").write_text(json.dumps({"KALSHI_KEY_ID": "abc"}))
    assert not kalshi_client.has_saved_key()          # key id saved but no private key file yet
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys" / "k.pem").write_text("not a real key, just needs to exist")
    assert kalshi_client.has_saved_key()


def test_kalshi_real_money_needs_a_saved_key(monkeypatch):
    monkeypatch.setattr(config.kalshi_client, "has_saved_key", lambda: False)
    with pytest.raises(config.ConfigError, match="Kalshi API key"):
        config.load({"PAPER_TRADING": "False", "EXCHANGE": "kalshi"})
    monkeypatch.setattr(config.kalshi_client, "has_saved_key", lambda: True)
    cfg = config.load({"PAPER_TRADING": "False", "EXCHANGE": "kalshi"})
    assert not cfg.paper and cfg.is_kalshi and cfg.can_short and cfg.data_exchange == "kraken"


def test_kalshi_paper_buys_the_near_the_money_contract_and_settles(tmp_path):
    cfg = settings(tmp_path, exchange="kalshi", paper=True)
    store = ee.Store(cfg.db_path, cfg.mode)
    prices = Prices(50500.0)                          # above the strike: a "yes" contract should win
    client = FakeKalshi(strike=50000.0, close_in=1800, yes_bid=0.55, yes_ask=0.60)
    eng = kalshi_engine.KalshiExecutionEngine(cfg, store, client, prices)
    market = eng.quote()
    assert market and market["ticker"] == "KXBTCD-TEST-T49999" and market["strike"] == 50000.0
    confident = decision(action="BUY", confidence_score=0.9)
    plan = risk.evaluate_kalshi(confident, market["book"], 300.0, prices.price, cfg.paper_start, cfg)
    assert plan.approved
    msg = eng.open_trade(plan, market)
    assert "Bought" in msg and eng.pos["status"] == "open" and eng.pos["count"] == plan.count
    assert store.get("kalshi_cash") < cfg.paper_start   # the cost (and fee) of the contracts were spent
    assert "already open" in eng.reconcile()
    eng.pos["close_time"] = time.time() - 10            # fast-forward past the close
    eng.manage()
    assert eng.pos is None
    row = store.db.execute("SELECT data FROM positions WHERE status='closed'").fetchone()
    closed = json.loads(row[0])
    assert closed["how"] == "won at settlement" and closed["pnl"] > 0


def test_kalshi_paper_sells_back_early_when_the_stop_is_crossed(tmp_path):
    cfg = settings(tmp_path, exchange="kalshi", paper=True)
    store = ee.Store(cfg.db_path, cfg.mode)
    prices = Prices(50000.0)
    client = FakeKalshi(strike=50000.0, close_in=1800, yes_bid=0.55, yes_ask=0.60)
    eng = kalshi_engine.KalshiExecutionEngine(cfg, store, client, prices)
    market = eng.quote()
    plan = risk.evaluate_kalshi(decision(action="BUY", confidence_score=0.9), market["book"], 300.0, prices.price,
                                cfg.paper_start, cfg)
    eng.open_trade(plan, market)
    assert eng.pos["stop"] < 50000.0
    prices.price = eng.pos["stop"] - 1                   # the view was invalidated
    eng.manage()
    assert eng.pos is None
    how = json.loads(store.db.execute("SELECT data FROM positions WHERE status='closed'").fetchone()[0])["how"]
    assert "invalidated" in how


def test_kalshi_live_entry_reads_the_real_fill_fields(tmp_path):
    cfg = settings(tmp_path, exchange="kalshi", paper=False)
    store = ee.Store(cfg.db_path, cfg.mode)
    prices = Prices(50500.0)
    client = FakeKalshi(strike=50000.0, close_in=1800, yes_bid=0.55, yes_ask=0.60)
    eng = kalshi_engine.KalshiExecutionEngine(cfg, store, client, prices)
    market = eng.quote()
    plan = risk.evaluate_kalshi(decision(action="BUY", confidence_score=0.9), market["book"], 300.0, prices.price,
                                client.balance(), cfg)
    assert plan.approved
    msg = eng.open_trade(plan, market)
    assert "Bought" in msg and client.placed and client.placed[0][0] == "yes"
    # the patient IOC at the bid can't actually cross, so it falls through to a taker fill at the ask
    assert eng.pos["entry"] == pytest.approx(0.60, abs=1e-4)


def test_bot_cycle_trades_kalshi_end_to_end(tmp_path):
    cfg = settings(tmp_path, exchange="kalshi", paper=True, style="careful")
    prices = Prices(50500.0)
    client = FakeKalshi(strike=50000.0, close_in=1800, yes_bid=0.55, yes_ask=0.60)
    prices.rows = [[i * 3600_000, 50000, 50200, 49900, 50100, 12] for i in range(260)]

    class Agent:
        def decide(self, snap):
            return decision(action="BUY", confidence_score=0.95), "raw"
    b = bot_main.Bot(cfg, data=prices, agent=Agent(), kalshi_client=client)
    assert b.kalshi and b.broker is b.engine
    verdict = b.cycle()
    assert "Bought" in verdict
    checks = b.store.get("checks")
    assert checks and all(c["ok"] for c in checks)
    assert "already open" in b.cycle()
