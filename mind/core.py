"""The AI bot itself: when to think, what it may do (the hard limits), its paper account and memory."""
import asyncio
import json
import os
import time

import aiohttp

from . import agent, calc, feeds, llm as llm_mod

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SETTINGS = {                     # name: (default, lowest, highest)
    "running": (False, None, None),
    "api_key": ("", None, None),
    "model": ("claude-sonnet-5-6", None, None),
    "trade_1h": (True, None, None),
    "trade_1d": (True, None, None),
    "hourly_every": (3, 1, 24),
    "forecasts": (3, 1, 5),
    "searches": (4, 0, 8),
    "daily_budget": (3.0, 0.1, 100.0),
    "start_balance": (100.0, 10.0, 100000.0),
    "max_position_pct": (0.05, 0.01, 0.25),
    "kelly_part": (0.25, 0.05, 1.0),
    "min_edge": (0.04, 0.01, 0.30),
    "max_open": (2, 1, 6),
    "stop_loss": (0.5, 0.1, 0.95),
    "daily_loss_pct": (0.10, 0.02, 0.50),
}
CHECKS = {"1h": [40], "1d": [1200, 600, 180]}       # think when this many minutes remain
WINDOW = 8                                          # how late a missed check may still run


class Mind:
    def __init__(self, folder=None):
        self.folder = folder or os.environ.get("MIND_DATA_DIR") or os.path.join(ROOT, "mind_data")
        self.cfg = {k: v[0] for k, v in SETTINGS.items()}
        self.cfg.update(self._read("settings.json", {}))
        self.state = {"balance": self.cfg["start_balance"], "open": [], "settled": [], "history": [],
                      "lessons": [], "log": [], "pending": [], "done": [], "spend": {}, "day": {}, "next_id": 1}
        self.state.update(self._read("state.json", {}))
        self.status = "Off"
        self.busy = False
        self.force = None                            # "1h" / "1d" from the Think now button
        self.lock = asyncio.Lock()
        self.task = None

    # ---- files ----
    def _read(self, name, default):
        try:
            with open(os.path.join(self.folder, name), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return default

    def _write(self, name, value):
        os.makedirs(self.folder, exist_ok=True)
        tmp = os.path.join(self.folder, name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(value, f, indent=1)
        os.replace(tmp, os.path.join(self.folder, name))

    def save(self):
        self._write("state.json", self.state)

    def configure(self, changes):
        for k, v in changes.items():
            if k not in SETTINGS:
                continue
            default, lo, hi = SETTINGS[k]
            if isinstance(default, bool):
                v = bool(v)
            elif k == "api_key":
                v = str(v).strip()
            elif k == "model":
                if v not in llm_mod.PRICES:
                    continue
            else:
                try:
                    v = type(default)(calc.clamp(float(v), lo, hi))
                except (TypeError, ValueError):
                    continue
            self.cfg[k] = v
        self._write("settings.json", self.cfg)

    def reset(self):
        """Fresh paper account. What it has learned (forecast history and lessons) is kept."""
        self.state.update(balance=self.cfg["start_balance"], open=[], settled=[], day={})
        self.save()

    def note(self, kind, text, **extra):
        self.state["log"] = (self.state["log"] + [dict(t=time.time(), kind=kind, text=text, **extra)])[-150:]
        self.save()

    # ---- money limits ----
    def today(self):
        return time.strftime("%Y-%m-%d")

    def spent_today(self):
        return self.state["spend"].get(self.today(), 0.0)

    def _on_cost(self, dollars):
        spend = self.state["spend"]
        spend[self.today()] = spend.get(self.today(), 0.0) + dollars
        self.state["spend"] = dict(sorted(spend.items())[-30:])
        self.save()

    def equity(self):
        return self.state["balance"] + sum(p.get("bid", p["entry"]) * p["count"] for p in self.state["open"])

    def halted(self):
        """True once today's loss reaches the daily limit: no new buys until tomorrow."""
        day = self.state["day"]
        if day.get("date") != self.today():
            self.state["day"] = day = {"date": self.today(), "start": self.equity(), "halted": False}
        if self.equity() <= day["start"] * (1 - self.cfg["daily_loss_pct"]):
            day["halted"] = True
        return day["halted"]

    def candidates(self, ev, quantiles, learned):
        out = []
        held = {p["event"] for p in self.state["open"]}
        if ev["event"] in held:                      # one position per market
            return out
        for s in ev["strikes"]:
            bid, ask = s["yes_bid"], s["yes_ask"]
            if not (0 < bid < ask < 1) or ask - bid > 0.06:
                continue
            model = calc.calibrate(calc.prob_above(quantiles, s["strike"]), learned)
            p_yes = learned["trust"] * model + (1 - learned["trust"]) * (bid + ask) / 2
            for side, cost, p in (("yes", s["yes_ask"], p_yes), ("no", s["no_ask"], 1 - p_yes)):
                if 0.08 <= cost <= 0.92:
                    edge = p - cost - calc.fee(cost)
                    if edge >= self.cfg["min_edge"]:
                        out.append({"ticker": s["ticker"], "strike": s["strike"], "side": side,
                                    "ask": cost, "p": p, "edge": edge})
        return sorted(out, key=lambda c: -c["edge"])[:5]

    def buy(self, ev, c, why):
        if self.halted():
            return "Not bought: today's loss limit is reached."
        if len(self.state["open"]) >= self.cfg["max_open"]:
            return f"Not bought: already holding {len(self.state['open'])} positions."
        count = calc.stake(self.state["balance"], c["p"], c["ask"], self.cfg["kelly_part"],
                           self.cfg["max_position_pct"])
        if count < 1:
            return "Not bought: the position limit is too small for one contract at this price."
        cost = c["ask"] * count + calc.fee(c["ask"], count)
        self.state["balance"] -= cost
        self.state["open"].append({"id": str(self.state["next_id"]), "event": ev["event"], "kind": ev["kind"],
                                   "ticker": c["ticker"], "strike": c["strike"], "side": c["side"],
                                   "count": count, "entry": c["ask"], "cost": cost, "bid": c["ask"],
                                   "p": c["p"], "close": ev["close"], "t": time.time(), "why": why})
        self.state["next_id"] += 1
        return f"Bought {count} {c['side'].upper()} above ${c['strike']:,.0f} at {c['ask']:.2f} (paper)."

    def _finish(self, pos, value, how):
        self.state["open"].remove(pos)
        self.state["balance"] += value
        pnl = value - pos["cost"]
        self.state["settled"] = (self.state["settled"] + [dict(pos, how=how, pnl=pnl, ended=time.time())])[-200:]
        self.note("result", f"{how.capitalize()}: {pos['side'].upper()} above ${pos['strike']:,.0f}, "
                            f"{'+' if pnl >= 0 else '-'}${abs(pnl):.2f}")

    def sell(self, pos, bid, how):
        if bid > 0:
            self._finish(pos, bid * pos["count"] - calc.fee(bid, pos["count"]), how)

    # ---- thinking ----
    async def think(self, session, ev):
        minutes = (ev["close"] - time.time()) / 60
        horizon = f"{minutes:.0f} minutes" if minutes < 120 else f"{minutes / 60:.1f} hours"
        model = llm_mod.LLM(self.cfg["api_key"], self.cfg["model"], self._on_cost)
        lessons = "\n".join(self.state["lessons"][-12:]) or "none yet"
        label = f"{ev['kind'].upper()} market closing {time.strftime('%a %H:%M', time.localtime(ev['close']))}"

        self.status = f"{label}: reading the market"
        spot, snapshot = await feeds.snapshot(session, ev["kind"])
        if not snapshot:
            raise llm_mod.LLMError("couldn't load price data")
        self.status = f"{label}: researching the news"
        notes = (await agent.research(model, session, snapshot, horizon, self.cfg["searches"])
                 if self.cfg["searches"] else "No web research.")
        self.status = f"{label}: arguing both sides"
        bull, bear = await agent.debate(model, session, snapshot, notes, horizon)
        self.status = f"{label}: forecasting"
        forecasts = await agent.forecast(model, session, snapshot, notes, bull, bear, horizon, lessons,
                                         self.cfg["forecasts"])
        quantiles = calc.combine(forecasts)

        fresh = (await feeds.events(session))[ev["kind"]]                  # prices moved while thinking
        ev = next((e for e in fresh if e["event"] == ev["event"]), None)
        if not ev:
            self.note("wait", f"{label} closed before the forecast was finished.")
            return
        learned = calc.learn(self.state["history"])
        self._remember(ev, quantiles, spot, notes)

        holdings = []
        for p in [p for p in self.state["open"] if p["event"] == ev["event"]]:
            s = next((s for s in ev["strikes"] if s["ticker"] == p["ticker"]), None)
            if s:
                m = calc.calibrate(calc.prob_above(quantiles, p["strike"]), learned)
                y = learned["trust"] * m + (1 - learned["trust"]) * (s["yes_bid"] + s["yes_ask"]) / 2
                p.update(p=y if p["side"] == "yes" else 1 - y, bid=s[p["side"] + "_bid"])
                holdings.append(p)
        cands = self.candidates(ev, quantiles, learned)
        summary = (f"BTC was {spot:,.0f}. In {horizon}: middle estimate {quantiles[3]:,.0f}, 80% range "
                   f"{quantiles[1]:,.0f} to {quantiles[5]:,.0f}.")
        detail = {"market": label, "forecast": summary, "research": notes, "bull": bull, "bear": bear,
                  "runs": [f["reasoning"] for f in forecasts]}
        if not cands and not holdings:
            self.note("wait", f"{label}: no price is far enough from our estimate to be worth the fee.", **detail)
            return
        self.status = f"{label}: deciding"
        d = await agent.decide(model, session, notes, summary, cands, holdings, lessons, minutes)

        final = (await feeds.events(session))[ev["kind"]]
        now = next((e for e in final if e["event"] == ev["event"]), None)
        if not now:
            self.note("wait", f"{label} closed before the decision was made.", **detail)
            return
        prices = {s["ticker"]: s for s in now["strikes"]}
        done = []
        for p in holdings:
            if p["id"] in d["sell"] and p in self.state["open"] and p["ticker"] in prices:
                self.sell(p, prices[p["ticker"]][p["side"] + "_bid"], "sold on a new view")
                done.append(f"Sold #{p['id']}.")
        if d["action"] == "buy" and 0 <= d["pick"] < len(cands):
            c = dict(cands[d["pick"]])
            ask = prices.get(c["ticker"], {}).get(c["side"] + "_ask", 0)
            if not (0 < ask < 1) or c["p"] - ask - calc.fee(ask) < self.cfg["min_edge"]:
                done.append("Not bought: the price moved and the edge is gone.")
            else:
                c["ask"] = ask
                done.append(self.buy(now, c, d["reasoning"]))
        self.note("trade" if done else "wait", f"{label}: " + (" ".join(done) or "decided to wait."),
                  why=d["reasoning"], against=d["against"], **detail)

    def _remember(self, ev, quantiles, spot, notes):
        """Keep the forecast so it can be scored once the market settles."""
        near = sorted((s for s in ev["strikes"] if 0 < s["yes_bid"] < s["yes_ask"] < 1),
                      key=lambda s: abs(s["strike"] - spot))[:5]
        if not near or any(p["event"] == ev["event"] for p in self.state["pending"]):
            return                                   # score each market once, on its first forecast
        self.state["pending"].append({
            "event": ev["event"], "close": ev["close"], "quantiles": quantiles, "spot": spot,
            "notes": notes[:600],
            "strikes": [{"ticker": s["ticker"], "strike": s["strike"],
                         "model": calc.prob_above(quantiles, s["strike"]),
                         "market": (s["yes_bid"] + s["yes_ask"]) / 2} for s in near]})
        self.save()

    async def settle(self, session):
        for pos in list(self.state["open"]):
            if time.time() < pos["close"]:
                continue
            m = await feeds.market(session, pos["ticker"])
            if m and m.get("result") in ("yes", "no"):
                won = m["result"] == pos["side"]
                self._finish(pos, pos["count"] * (1.0 if won else 0.0), "won" if won else "lost")
        for rec in list(self.state["pending"]):
            if time.time() < rec["close"] + 90:
                continue
            scored, value = [], None
            for s in rec["strikes"]:
                m = await feeds.market(session, s["ticker"])
                if m and m.get("result") in ("yes", "no"):
                    scored.append({"event": rec["event"], "model": s["model"], "market": s["market"],
                                   "y": 1 if m["result"] == "yes" else 0})
                    value = m.get("expiration_value") or value
            if not scored and time.time() < rec["close"] + 86400:
                continue
            self.state["pending"].remove(rec)
            self.state["history"] = (self.state["history"] + scored)[-2000:]
            self.save()
            await self._learn_from(session, rec, value)

    async def _learn_from(self, session, rec, value):
        """Write a lesson when the price landed outside the forecast, or money was on the line."""
        traded = [p for p in self.state["settled"] if p["event"] == rec["event"]]
        try:
            actual = float(str(value).replace(",", "").replace("$", ""))
        except ValueError:
            return
        q = rec["quantiles"]
        if (q[1] <= actual <= q[5] and not traded) or not self.cfg["api_key"] \
                or self.spent_today() >= self.cfg["daily_budget"]:
            return
        record = (f"BTC was {rec['spot']:,.0f}. Forecast middle {q[3]:,.0f}, 80% range {q[1]:,.0f}-{q[5]:,.0f}. "
                  f"Actual: {actual:,.0f}.\nNotes at the time: {rec['notes']}\n"
                  + "\n".join(f"Trade: {p['side']} above {p['strike']:,.0f} paid {p['entry']:.2f}, "
                              f"result {p['pnl']:+.2f}. Reason: {p['why'][:300]}" for p in traded))
        try:
            model = llm_mod.LLM(self.cfg["api_key"], self.cfg["model"], self._on_cost)
            self.state["lessons"] = (self.state["lessons"] + [await agent.reflect(model, session, record)])[-30:]
            self.save()
        except llm_mod.LLMError as e:
            self.note("error", f"Couldn't write a lesson: {e}")

    def due(self, events):
        """The markets that have reached a thinking time and haven't had it yet."""
        now, out = time.time(), []
        for kind in ("1h", "1d"):
            if not self.cfg["trade_" + kind]:
                continue
            for ev in events[kind][:1]:
                minutes = (ev["close"] - now) / 60
                if kind == "1h" and time.localtime(ev["close"]).tm_hour % self.cfg["hourly_every"]:
                    continue
                for check in CHECKS[kind]:
                    key = f"{ev['event']}@{check}"
                    if check - WINDOW < minutes <= check and key not in self.state["done"]:
                        out.append((key, ev))
        return out

    async def watch_stops(self, session, events):
        prices = {s["ticker"]: s for k in events for e in events[k] for s in e["strikes"]}
        for p in list(self.state["open"]):
            s = prices.get(p["ticker"])
            if not s:
                continue
            p["bid"] = s[p["side"] + "_bid"]
            if 0 < p["bid"] <= p["entry"] * (1 - self.cfg["stop_loss"]):
                self.sell(p, p["bid"], "stopped out")

    async def step(self, session):
        await self.settle(session)
        events = await feeds.events(session) if (self.state["open"] or self.cfg["running"] or self.force) else None
        if events is None:
            self.status = "Off"
            return
        await self.watch_stops(session, events)
        self.halted()
        jobs = self.due(events) if self.cfg["running"] else []
        if self.force:
            kind, self.force = self.force, None
            ev = next((e for e in events[kind] if e["close"] - time.time() > 8 * 60), None)
            if ev:
                jobs.append((None, ev))
            else:
                self.note("error", f"No {kind.upper()} market with enough time left right now.")
        for key, ev in jobs:
            if key:                                  # marked first: a failure never loops and re-bills
                self.state["done"] = (self.state["done"] + [key])[-200:]
                self.save()
            if not self.cfg["api_key"]:
                self.note("error", "Add your Anthropic API key in Settings so it can think.")
            elif self.spent_today() >= self.cfg["daily_budget"]:
                self.note("wait", f"Daily thinking budget (${self.cfg['daily_budget']:.2f}) used up.")
            else:
                self.busy = True
                try:
                    await self.think(session, ev)
                except llm_mod.LLMError as e:
                    self.note("error", f"Couldn't finish thinking: {e}")
                finally:
                    self.busy = False
        self.status = "Waiting for the next check" if self.cfg["running"] else "Off"
        self.save()

    async def run(self):
        async with aiohttp.ClientSession() as session:
            while True:
                try:
                    await self.step(session)
                except asyncio.CancelledError:
                    raise
                except Exception as e:               # one bad reply must not stop the bot
                    self.note("error", f"{type(e).__name__}: {e}")
                for _ in range(15):
                    if self.force:
                        break
                    await asyncio.sleep(1)

    def view(self):
        cfg = {k: v for k, v in self.cfg.items() if k != "api_key"}
        return {"settings": cfg, "has_key": bool(self.cfg["api_key"]), "status": self.status, "busy": self.busy,
                "balance": self.state["balance"], "equity": self.equity(), "halted": bool(self.state["day"].get("halted")),
                "spent": self.spent_today(), "open": self.state["open"], "settled": self.state["settled"][::-1][:30],
                "log": self.state["log"][::-1][:40], "lessons": self.state["lessons"][::-1][:10],
                "score": calc.learn(self.state["history"])}
