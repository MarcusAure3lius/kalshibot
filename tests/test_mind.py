"""The AI bot, offline: the model and the market are stand-ins."""
import asyncio
import time

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from mind import agent, calc, core, feeds, llm
from mind import web as mind_web


def event(close_in=40 * 60, yes_ask=0.50):
    return {"event": "E1", "kind": "1h", "close": time.time() + close_in,
            "strikes": [{"ticker": "E1-T100000", "strike": 100000.0, "yes_bid": yes_ask - 0.02,
                         "yes_ask": yes_ask, "no_bid": 1 - yes_ask, "no_ask": round(1.02 - yes_ask, 2)}]}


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


def test_limits(tmp_path):
    m = core.Mind(str(tmp_path))
    learned = calc.learn([])
    assert m.candidates(event(), quantiles(100000), learned) == []          # agrees with the market
    best = m.candidates(event(), quantiles(100700), learned)[0]
    assert best["side"] == "yes" and best["edge"] >= 0.04
    assert "Bought" in m.buy(event(), best, "test")
    assert m.state["open"][0]["cost"] <= 100 * 0.05 + 0.2
    assert m.candidates(event(), quantiles(100700), learned) == []          # one per market
    m.state["balance"] -= 20
    assert m.halted() and "loss limit" in m.buy(event(), best, "test")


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
    monkeypatch.setattr(feeds, "events", events)
    m = core.Mind(str(tmp_path))
    m.configure({"api_key": "k", "running": True, "hourly_every": 1})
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
