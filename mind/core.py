"""The AI bot itself: when to think, what it may do (the hard limits), its paper account and memory."""
import asyncio
import json
import os
import time

import aiohttp

from . import agent, broker, calc, feeds, llm as llm_mod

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
    "options_weight": (0.33, 0.0, 1.0),            # how much the options market counts against the AI's forecast
    "max_open": (2, 1, 6),
    "daily_loss_pct": (0.10, 0.02, 0.50),
    "order_style": ("maker", None, None),           # maker: rest a cheaper limit order; taker: pay the ask
    "maker_wait": (120, 20, 900),
    "exit_margin": (0.03, 0.01, 0.20),              # sell early when the bid beats our value by this
    "live": (False, None, None),                    # real money; only the LIVE switch can set it
    "kalshi_key_id": ("", None, None),
    "kalshi_private_key": ("", None, None),
    "live_max_trade": (2.0, 0.5, 500.0),            # dollars
    "live_max_open_dollars": (10.0, 0.5, 2000.0),
    "live_daily_loss": (5.0, 0.5, 1000.0),
}
SECRETS = ("api_key", "kalshi_key_id", "kalshi_private_key")
CHECKS = {"1h": [40], "1d": [1200, 600, 180]}       # think when this many minutes remain
WINDOW = 8                                          # how late a missed check may still run


class Mind:
    def __init__(self, folder=None):
        self.folder = folder or os.environ.get("MIND_DATA_DIR") or os.path.join(ROOT, "mind_data")
        self.home = ROOT                             # where the main bot keeps its Kalshi key
        self.cfg = {k: v[0] for k, v in SETTINGS.items()}
        self.cfg.update(self._read("settings.json", {}))
        self.state = {"balance": self.cfg["start_balance"], "open": [], "settled": [], "history": [],
                      "lessons": [], "log": [], "pending": [], "done": [], "spend": {}, "days": {}, "orders": [],
                      "next_id": 1}
        self.state.update(self._read("state.json", {}))
        self.cfg["live"] = False                     # every start is on paper; you switch LIVE on yourself
        self._account = None
        self.session = None
        self.live_cash = None
        self.watch = {}                              # position/order id -> consecutive bad ticks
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
            if k not in SETTINGS or k == "live":
                continue
            default, lo, hi = SETTINGS[k]
            if isinstance(default, bool):
                v = bool(v)
            elif k in SECRETS:
                v = str(v).strip()
                self._account = None
            elif k == "order_style":
                if v not in ("maker", "taker"):
                    continue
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
        """Fresh paper account. Real trades and what it has learned are kept."""
        self.state.update(balance=self.cfg["start_balance"], open=self.positions(True),
                          settled=[t for t in self.state["settled"] if t.get("live")],
                          orders=[o for o in self.state["orders"] if o["live"]], days={})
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

    def kalshi_keys(self):
        """(key ID, private key): the ones typed into this page, else the main bot's saved ones.

        The main bot's are read where they are each time, never copied into this bot's files.
        """
        key_id, pem = self.cfg["kalshi_key_id"], self.cfg["kalshi_private_key"]
        if key_id and pem:
            return key_id, pem
        try:
            with open(os.path.join(self.home, "settings.json"), encoding="utf-8") as f:
                key_id = str(json.load(f).get("KALSHI_KEY_ID") or "").strip()
            with open(os.path.join(self.home, "keys", "kalshi_private_key.pem"), encoding="utf-8") as f:
                pem = f.read().strip()
        except (OSError, ValueError, AttributeError):
            return "", ""
        return (key_id, pem) if key_id and pem else ("", "")

    def anthropic_key(self):
        return self.cfg["api_key"] or os.environ.get("ANTHROPIC_API_KEY", "").strip()

    def account(self, session):
        key_id, pem = self.kalshi_keys()
        if not (key_id and pem):
            raise broker.BrokerError("add your Kalshi key ID and private key in Settings")
        if self._account is None or self._account.session is not session or self._account.key_id != key_id:
            try:
                self._account = broker.Account(session, key_id, pem)
            except (ValueError, TypeError):
                raise broker.BrokerError("that private key couldn't be read; paste the whole file")
        return self._account

    async def go_live(self, session):
        """Switch to real money, but only after Kalshi accepts the key."""
        self.live_cash = await self.account(session).cash()
        self.cfg["live"] = True
        self._write("settings.json", self.cfg)
        self.note("trade", f"LIVE: real money is on. Kalshi balance ${self.live_cash:,.2f}.")

    async def go_paper(self, session):
        self.cfg["live"] = False
        self._write("settings.json", self.cfg)
        await self.cancel_orders(session, live_only=True)
        self.note("result", "Back to paper. No new real-money orders.")

    def positions(self, live):
        return [p for p in self.state["open"] if bool(p.get("live")) == live]

    def equity(self):
        return self.state["balance"] + sum(p.get("bid", p["entry"]) * p["count"] for p in self.positions(False)) \
            + sum(o["reserved"] for o in self.state["orders"] if not o["live"])

    def live_today(self):
        """Today's result of the bot's own real trades: finished ones plus open ones at the bid."""
        day = self.today()
        done = sum(t["pnl"] for t in self.state["settled"]
                   if t.get("live") and time.strftime("%Y-%m-%d", time.localtime(t["ended"])) == day)
        return done + sum(p.get("bid", p["entry"]) * p["count"] - p["cost"] for p in self.positions(True))

    def halted(self, live=None):
        """True once today's loss reaches the daily limit: no new buys until tomorrow."""
        live = self.cfg["live"] if live is None else live
        key = "live" if live else "paper"
        day = self.state["days"].get(key)
        if not day or day["date"] != self.today():
            self.state["days"][key] = day = {"date": self.today(), "start": self.equity(), "halted": False}
        lost = (self.live_today() <= -self.cfg["live_daily_loss"] if live
                else self.equity() <= day["start"] * (1 - self.cfg["daily_loss_pct"]))
        day["halted"] = day["halted"] or lost
        return day["halted"]

    def model_prob(self, quantiles, strike, spot, seconds, smile, learned):
        """(chance above the strike, the options market's own figure): the AI's forecast, corrected
        by its record, then averaged with what options traders are pricing."""
        p = calc.calibrate(calc.prob_above(quantiles, strike), learned)
        opt = calc.option_prob(smile, spot, strike, seconds)
        if opt is None:
            return p, None
        # The nearest option expiry is hours or days away, so it says little about the next hour and
        # would make short windows look far wilder than they are. It counts less as the close nears.
        w = self.cfg["options_weight"] * calc.clamp(seconds / (12 * 3600), 0.0, 1.0)
        return (1 - w) * p + w * opt, opt

    def edge_needed(self, forecast):
        """A jumpy market makes every estimate shakier, so ask for more before buying."""
        return self.cfg["min_edge"] * (1.5 if (forecast or {}).get("regime") == "jumpy" else 1.0)

    def candidates(self, ev, quantiles, learned, forecast=None):
        forecast = forecast or {}
        out = []
        held = {p["event"] for p in self.positions(self.cfg["live"])} | \
               {o["event"] for o in self.state["orders"] if o["live"] == self.cfg["live"]}
        if ev["event"] in held:                      # one position per market
            return out
        for s in ev["strikes"]:
            bid, ask = s["yes_bid"], s["yes_ask"]
            if not (0 < bid < ask < 1) or ask - bid > 0.06:
                continue
            model, opt = self.model_prob(quantiles, s["strike"], forecast.get("spot"),
                                         ev["close"] - time.time(), forecast.get("smile"), learned)
            p_yes = learned["trust"] * model + (1 - learned["trust"]) * (bid + ask) / 2
            for side, cost, p in (("yes", s["yes_ask"], p_yes), ("no", s["no_ask"], 1 - p_yes)):
                if 0.08 <= cost <= 0.92:
                    edge = p - cost - calc.fee(cost)
                    if edge >= self.edge_needed(forecast):
                        out.append({"ticker": s["ticker"], "strike": s["strike"], "side": side,
                                    "options": None if opt is None else opt if side == "yes" else 1 - opt,
                                    "ask": cost, "p": p, "edge": edge})
        return sorted(out, key=lambda c: -c["edge"])[:5]

    async def buy(self, session, ev, c, why, forecast=None):
        """Every limit is checked here, whatever the model said. Returns a sentence for the log."""
        async with self.lock:
            live = self.cfg["live"]
            waiting = [o for o in self.state["orders"] if o["live"] == live]
            if self.halted(live):
                return "Not bought: today's loss limit is reached."
            if any(x["event"] == ev["event"] for x in self.positions(live) + waiting):
                return "Not bought: already holding or bidding in this market."
            if len(self.positions(live)) + len(waiting) >= self.cfg["max_open"]:
                return f"Not bought: already holding or bidding for {self.cfg['max_open']}."
            book = await feeds.book(session, c["ticker"])
            if not book or not book["asks"][c["side"]]:
                return "Not bought: nothing is for sale right now."
            ask = book["asks"][c["side"]][0][0]
            bid = max((p for p, _ in book["bids"][c["side"]]), default=0.0)
            maker = self.cfg["order_style"] == "maker"
            price = round(min(bid + 0.01, ask - 0.01) if maker else ask, 2)
            if not 0 < price < 1 or c["p"] - price - (0 if maker else calc.fee(price)) < self.edge_needed(forecast):
                return "Not bought: the price moved and the edge is gone."
            try:
                if live:
                    account = self.account(session)
                    if await account.position(c["ticker"]) or \
                            any(o.get("status") == "resting" for o in await account.orders(c["ticker"])):
                        return "Not bought: your account already has a position or order in this market."
                    self.live_cash = cash = await account.cash(ev.get("shard"))
                    room = self.cfg["live_max_open_dollars"] - sum(p["cost"] for p in self.positions(True)) \
                        - sum(o["reserved"] for o in waiting)
                    count = calc.stake(cash, c["p"], price, self.cfg["kelly_part"], self.cfg["max_position_pct"])
                    count = min(count, int(min(self.cfg["live_max_trade"], room, cash) // (price + calc.fee(price))))
                else:
                    count = calc.stake(self.state["balance"], c["p"], price, self.cfg["kelly_part"],
                                       self.cfg["max_position_pct"])
                if count < 1:
                    return "Not bought: your limits are too small for one contract at this price."
                order = {"id": str(self.state["next_id"]), "cid": broker.new_client_id(), "order_id": None,
                         "live": live, "maker": maker, "event": ev["event"], "kind": ev["kind"],
                         "ticker": c["ticker"], "strike": c["strike"], "side": c["side"], "count": count,
                         "price": price, "reserved": price * count + calc.fee(price, count), "p": c["p"],
                         "close": ev["close"], "t": time.time(), "why": why, "fc": forecast}
                self.state["next_id"] += 1
                self.state["orders"].append(order)
                if not live:
                    self.state["balance"] -= order["reserved"]
                self.save()                          # written down before anything is sent
                tag = f"{count} {c['side'].upper()} above ${c['strike']:,.0f} at {price:.2f}" + \
                    (" with REAL money" if live else " (paper)")
                if live:
                    side, yes_price = broker.yes_terms(c["side"], price)
                    try:
                        reply = await account.place(
                            c["ticker"], side, yes_price, count,
                            "good_till_canceled" if maker else "immediate_or_cancel", order["cid"],
                            post_only=maker, expires=time.time() + self.cfg["maker_wait"] if maker else None)
                    except broker.BrokerError as e:
                        if not e.unknown:
                            self.state["orders"].remove(order)
                            return f"Not bought: {e}"
                        return f"Order sent but not confirmed ({e}). Checking Kalshi before doing anything else."
                    order["order_id"] = reply.get("order_id")
                    if not maker:
                        got = broker.num(reply.get("fill_count"))
                        avg = broker.num(reply.get("average_fill_price")) or yes_price
                        avg = avg if c["side"] == "yes" else 1 - avg
                        self._filled(order, got, avg, got * broker.num(reply.get("average_fee_paid")))
                        return f"Bought {int(got)} of {tag}." if got else "Not bought: the order didn't fill."
                elif not maker:
                    got, avg = calc.walk(book["asks"][c["side"]], count, price)
                    self._filled(order, got, avg, calc.fee(avg, got) if got else 0)
                    return f"Bought {got} of {tag}." if got else "Not bought: the order didn't fill."
                self.save()
                return f"Bidding for {tag}; cancels if not filled in {self.cfg['maker_wait']}s."
            except broker.BrokerError as e:
                return f"Not bought: {e}"

    def _filled(self, order, count, price, fees):
        """An order is finished: turn what filled into a position and give back the rest."""
        self.state["orders"].remove(order)
        if not order["live"]:
            self.state["balance"] += order["reserved"]
        if count > 0:
            cost = price * count + fees
            if not order["live"]:
                self.state["balance"] -= cost
            self.state["open"].append({k: order[k] for k in ("id", "live", "event", "kind", "ticker", "strike",
                                                            "side", "p", "close", "why", "fc")} |
                                      {"count": int(count), "entry": price, "cost": cost, "bid": price,
                                       "t": time.time()})
        self.save()

    async def check_order(self, session, order, book, cancel=False):
        """Follow a resting (or unconfirmed) order. Cancels it when it has waited long enough."""
        expired = cancel or time.time() - order["t"] >= self.cfg["maker_wait"] or time.time() >= order["close"]
        if not order["live"]:
            got, _ = calc.walk(book["asks"][order["side"]], order["count"], order["price"]) if book else (0, 0)
            if got >= order["count"] or expired:
                got = min(got, order["count"])
                self._filled(order, got, order["price"], 0)
                self.note("trade" if got else "wait",
                          f"Paper bid filled: {got} {order['side'].upper()} above ${order['strike']:,.0f}." if got
                          else f"Bid above ${order['strike']:,.0f} didn't fill; cancelled.")
            return
        account = self.account(session)
        if not order["order_id"]:                    # we never heard back: look for it by our own id
            found = next((o for o in await account.orders(order["ticker"])
                          if o.get("client_order_id") == order["cid"]), None)
            if found:
                order["order_id"] = found["order_id"]
            elif time.time() - order["t"] > 90:
                self._filled(order, 0, order["price"], 0)
                self.note("error", "An unconfirmed order never appeared on Kalshi. Check your Kalshi account.")
                return
            else:
                return
        info = await account.order(order["order_id"])
        if info.get("status") == "resting":
            if not expired:
                return
            try:
                await account.cancel(order["order_id"], order["ticker"])
            except broker.BrokerError as e:
                if e.unknown:
                    return                           # look again next tick
            info = await account.order(order["order_id"])
            if info.get("status") == "resting":
                return
        got = broker.num(info.get("fill_count_fp"))
        fees = broker.num(info.get("taker_fees_dollars")) + broker.num(info.get("maker_fees_dollars"))
        self._filled(order, got, order["price"], fees)
        self.note("trade" if got else "wait",
                  f"REAL bid filled: {int(got)} {order['side'].upper()} above ${order['strike']:,.0f}." if got
                  else f"Real bid above ${order['strike']:,.0f} didn't fill; cancelled.")

    async def cancel_orders(self, session, live_only=False):
        async with self.lock:
            for order in list(self.state["orders"]):
                if live_only and not order["live"]:
                    continue
                try:
                    book = await feeds.book(session, order["ticker"])
                    await self.check_order(session, order, book, cancel=True)
                except broker.BrokerError as e:
                    self.note("error", f"Couldn't cancel an order, check Kalshi: {e}")

    def _finish(self, pos, count, value, how):
        """Close `count` contracts of a position for `value` dollars."""
        part = pos["cost"] * count / pos["count"]
        pnl = value - part
        if not pos.get("live"):
            self.state["balance"] += value
        done = dict(pos, count=count, cost=part, how=how, pnl=pnl, ended=time.time())
        done.pop("fc", None)
        self.state["settled"] = (self.state["settled"] + [done])[-500:]
        pos["count"] -= count
        pos["cost"] -= part
        if pos["count"] <= 0:
            self.state["open"].remove(pos)
        self.note("result", f"{'REAL ' if pos.get('live') else ''}{how}: {pos['side'].upper()} above "
                            f"${pos['strike']:,.0f}, {'+' if pnl >= 0 else '-'}${abs(pnl):.2f}")

    async def sell(self, session, pos, how):
        """Sell into the bids that are really there."""
        async with self.lock:
            if pos not in self.state["open"]:
                return False
            book = await feeds.book(session, pos["ticker"])
            bids = sorted(book["bids"][pos["side"]], reverse=True) if book else []
            if not bids:
                return False
            if not pos.get("live"):
                flipped = [(1 - p, size) for p, size in bids]     # walk() takes cheapest first
                got, avg = calc.walk(flipped, pos["count"], 1.0)
                if not got:
                    return False
                price = 1 - avg
                self._finish(pos, got, price * got - calc.fee(price, got), how)
                return True
            try:
                account = self.account(session)
                held = await account.position(pos["ticker"])
                held = held if pos["side"] == "yes" else -held
                count = int(min(pos["count"], held))
                if count < 1:
                    return False
                floor = max(0.01, round(bids[0][0] - 0.02, 2))     # worst price accepted
                side, yes_price = broker.yes_terms(pos["side"], floor)
                side = "ask" if side == "bid" else "bid"          # the opposite order sells it
                reply = await account.place(pos["ticker"], side, yes_price, count, "immediate_or_cancel",
                                            broker.new_client_id(), reduce_only=True)
                got = broker.num(reply.get("fill_count"))
                if not got:
                    return False
                avg = broker.num(reply.get("average_fill_price")) or yes_price
                price = avg if pos["side"] == "yes" else 1 - avg
                self._finish(pos, int(got), price * got - got * broker.num(reply.get("average_fee_paid")), how)
                return True
            except broker.BrokerError as e:
                self.note("error", f"Couldn't sell, check Kalshi: {e}")
                return False

    async def reconcile(self, session):
        """Real positions must match the account: if you sold one by hand, stop tracking it."""
        for pos in self.positions(True):
            if time.time() - pos["t"] < 60 or time.time() >= pos["close"]:
                continue
            held = await self.account(session).position(pos["ticker"])
            held = int(max(0, held if pos["side"] == "yes" else -held))
            if held < pos["count"]:
                missing = pos["count"] - held
                self.note("error", f"Your account holds {held} above ${pos['strike']:,.0f}, fewer than the bot "
                                   "bought. Counted the rest as closed at the current bid (an estimate).")
                self._finish(pos, missing, pos["bid"] * missing, "closed outside the bot")

    async def fast_check(self, session):
        """Every few seconds, with no AI call: re-price what is held or bid for, and act on it."""
        if not (self.state["open"] or self.state["orders"]):
            return
        spot, vol = await feeds.price(session), await feeds.minute_vol(session)
        learned = calc.learn_cached(self.state["history"])
        now = time.time()

        def fair(item, book):
            f = item.get("fc")
            if not (f and spot and book and book["asks"]["yes"] and book["bids"]["yes"]):
                return None
            mid = (book["asks"]["yes"][0][0] + max(p for p, _ in book["bids"]["yes"])) / 2
            model, _ = self.model_prob(calc.fair_quantiles(f, spot, now, vol), item["strike"], spot,
                                       item["close"] - now, f.get("smile"), learned)
            p = learned["trust"] * model + (1 - learned["trust"]) * mid
            return p if item["side"] == "yes" else 1 - p

        for order in list(self.state["orders"]):
            book = await feeds.book(session, order["ticker"])
            p = fair(order, book)
            gone = p is not None and p - order["price"] < self.cfg["min_edge"] / 2
            async with self.lock:
                if order in self.state["orders"]:
                    try:
                        await self.check_order(session, order, book, cancel=gone)
                    except broker.BrokerError as e:
                        self.note("error", f"Couldn't check a real order: {e}")
        for pos in list(self.state["open"]):
            if now >= pos["close"]:
                continue
            book = await feeds.book(session, pos["ticker"])
            if not book or not book["bids"][pos["side"]]:
                continue
            pos["bid"] = max(p for p, _ in book["bids"][pos["side"]])
            p = fair(pos, book)
            if p is not None:
                pos["p"] = p
            reason = None
            if p is not None and pos["bid"] - calc.fee(pos["bid"]) >= p + self.cfg["exit_margin"]:
                reason = "sold above our value"
            self.watch[pos["id"]] = self.watch.get(pos["id"], 0) + 1 if reason else 0
            if self.watch[pos["id"]] >= 2:           # twice in a row, so one odd quote can't trigger it
                await self.sell(session, pos, reason)

    async def kill(self, session):
        """Stop, cancel every order, and try to sell everything."""
        self.cfg["running"] = False
        self.force = None
        self._write("settings.json", self.cfg)
        await self.cancel_orders(session)
        for pos in list(self.state["open"]):
            await self.sell(session, pos, "sold by the kill switch")
        left = len(self.state["open"])
        self.note("error" if left else "result",
                  f"Kill switch: stopped. {left} position(s) couldn't be sold, check Kalshi." if left
                  else "Kill switch: stopped, nothing open.")

    # ---- thinking ----
    async def think(self, session, ev):
        minutes = (ev["close"] - time.time()) / 60
        horizon = f"{minutes:.0f} minutes" if minutes < 120 else f"{minutes / 60:.1f} hours"
        model = llm_mod.LLM(self.anthropic_key(), self.cfg["model"], self._on_cost)
        lessons = "\n".join(self.state["lessons"][-12:]) or "none yet"
        label = f"{ev['kind'].upper()} market closing {time.strftime('%a %H:%M', time.localtime(ev['close']))}"

        self.status = f"{label}: reading the market"
        spot, snapshot = await feeds.snapshot(session, ev["kind"])
        if not snapshot:
            raise llm_mod.LLMError("couldn't load price data")
        rows, recent = await feeds.regime_candles(session, ev["kind"])
        regime = calc.regime(rows, recent)
        opts = await feeds.options(session, spot, ev["close"])
        smile = opts["smile"] if opts else None
        facts = [f"Market type now: {regime or 'unknown'}" + (" (needs a bigger edge to buy)" if regime == "jumpy" else "") + "."]
        if opts:
            iv = calc.smile_iv(smile, spot)
            move = spot * iv * (max(ev["close"] - time.time(), 60) / (365 * 86400)) ** 0.5
            facts.append(f"Options market: volatility {iv:.0%} a year, a typical move of about ${move:,.0f} by the close (for windows under a few hours this usually overstates it).")
        else:
            facts.append("Options prices unavailable.")
        snapshot += "\n\n" + "\n".join(facts)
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
        self._remember(ev, quantiles, spot, notes, regime)

        forecast = {"q": quantiles, "spot": spot, "t": time.time(), "close": ev["close"],
                    "vol": await feeds.minute_vol(session), "smile": smile, "regime": regime}
        holdings = []
        for p in [p for p in self.positions(self.cfg["live"]) if p["event"] == ev["event"]]:
            s = next((s for s in ev["strikes"] if s["ticker"] == p["ticker"]), None)
            if s:
                m, _ = self.model_prob(quantiles, p["strike"], spot, ev["close"] - time.time(), smile, learned)
                y = learned["trust"] * m + (1 - learned["trust"]) * (s["yes_bid"] + s["yes_ask"]) / 2
                p.update(p=y if p["side"] == "yes" else 1 - y, bid=s[p["side"] + "_bid"], fc=forecast)
                holdings.append(p)
        cands = self.candidates(ev, quantiles, learned, forecast)
        summary = (f"BTC was {spot:,.0f}. In {horizon}: middle estimate {quantiles[3]:,.0f}, 80% range "
                   f"{quantiles[1]:,.0f} to {quantiles[5]:,.0f}. " + " ".join(facts))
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
        done = []
        for p in holdings:
            if p["id"] in d["sell"] and await self.sell(session, p, "sold on a new view"):
                done.append(f"Sold #{p['id']}.")
        if d["action"] == "buy" and 0 <= d["pick"] < len(cands):
            done.append(await self.buy(session, now, cands[d["pick"]], d["reasoning"], forecast))
        self.note("trade" if done else "wait", f"{label}: " + (" ".join(done) or "decided to wait."),
                  why=d["reasoning"], against=d["against"], **detail)

    def _remember(self, ev, quantiles, spot, notes, regime=None):
        """Keep the forecast so it can be scored once the market settles."""
        near = sorted((s for s in ev["strikes"] if 0 < s["yes_bid"] < s["yes_ask"] < 1),
                      key=lambda s: abs(s["strike"] - spot))[:5]
        if not near or any(p["event"] == ev["event"] for p in self.state["pending"]):
            return                                   # score each market once, on its first forecast
        self.state["pending"].append({
            "event": ev["event"], "close": ev["close"], "quantiles": quantiles, "spot": spot,
            "notes": notes[:600], "regime": regime,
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
                self._finish(pos, pos["count"], pos["count"] * (1.0 if won else 0.0), "won" if won else "lost")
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
        if (q[1] <= actual <= q[5] and not traded) or not self.anthropic_key() \
                or self.spent_today() >= self.cfg["daily_budget"]:
            return
        record = (f"BTC was {rec['spot']:,.0f}. Market type: {rec.get('regime') or 'unknown'}. Forecast middle {q[3]:,.0f}, 80% range {q[1]:,.0f}-{q[5]:,.0f}. "
                  f"Actual: {actual:,.0f}.\nNotes at the time: {rec['notes']}\n"
                  + "\n".join(f"Trade: {p['side']} above {p['strike']:,.0f} paid {p['entry']:.2f}, "
                              f"result {p['pnl']:+.2f}. Reason: {p['why'][:300]}" for p in traded))
        try:
            model = llm_mod.LLM(self.anthropic_key(), self.cfg["model"], self._on_cost)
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

    async def step(self, session):
        await self.settle(session)
        if not (self.cfg["running"] or self.force):
            self.status = "Off"
            return
        events = await feeds.events(session)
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
            if not self.anthropic_key():
                self.note("error", "Add your Anthropic API key in Settings so it can think.")
            elif self.spent_today() >= self.cfg["daily_budget"]:
                self.note("wait", f"Daily thinking budget (${self.cfg['daily_budget']:.2f}) used up.")
            else:
                self.busy = True
                try:
                    await self.think(session, ev)
                except (llm_mod.LLMError, broker.BrokerError) as e:
                    self.note("error", f"Couldn't finish thinking: {e}")
                finally:
                    self.busy = False
        self.status = "Waiting for the next check" if self.cfg["running"] else "Off"
        self.save()

    async def watch_loop(self, session):
        ticks = 0
        while True:
            try:
                await self.fast_check(session)
                if ticks % 20 == 0:
                    if self.positions(True):
                        async with self.lock:
                            await self.reconcile(session)
                    if self.cfg["live"]:
                        self.live_cash = await self.account(session).cash()
                if self.state["open"]:
                    self.save()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.note("error", f"Watcher: {type(e).__name__}: {e}")
            ticks += 1
            await asyncio.sleep(3)

    async def run(self):
        async with aiohttp.ClientSession() as session:
            self.session = session
            watcher = asyncio.create_task(self.watch_loop(session))
            try:
                await self._think_loop(session)
            finally:
                watcher.cancel()

    async def _think_loop(self, session):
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
        cfg = {k: v for k, v in self.cfg.items() if k not in SECRETS}
        score = calc.learn_cached(self.state["history"])
        live = self.cfg["live"]
        mine = [t for t in self.state["settled"] if bool(t.get("live")) == live]
        return {"settings": cfg, "has_key": bool(self.anthropic_key()),
                "has_kalshi": all(self.kalshi_keys()),
                "main_bot_key": all(self.kalshi_keys()) and not (self.cfg["kalshi_key_id"] and self.cfg["kalshi_private_key"]),
                "status": self.status, "busy": self.busy, "live": live,
                "equity": self.live_cash if live else self.equity(), "halted": self.halted(),
                "spent": self.spent_today(), "open": [{k: v for k, v in p.items() if k != "fc"} for p in self.state["open"]],
                "orders": [{k: o[k] for k in ("side", "count", "strike", "price", "live")} for o in self.state["orders"]],
                "settled": mine[::-1][:30], "record": calc.record(mine, score),
                "log": self.state["log"][::-1][:40], "lessons": self.state["lessons"][::-1][:10], "score": score}
