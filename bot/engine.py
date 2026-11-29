"""The trading brain. Time is passed in, so live trading and backtests run the same code.

Every step, in this order:
  1. Exits:   take-profit / stop-loss / trailing stop on open positions. Always runs, even
              when new entries are paused, so open risk is always managed.
  2. Setups:  momentum, late favorite (and the optional maker / lag / final-minute ones)
              produce candidates from their checklists.
  3. Gate:    each candidate must pass confirmation, the schedule, cooldowns, caps,
              volatility, spread and depth rules. Any "no" = no trade, logged with the reason.
  4. Size:    sizing mode (fixed / vol / kelly), then the per-trade and paced window caps.
  5. Send:    one order per candidate, slippage-capped, journaled with its reason.
"""
import collections
import math
import os
import time

import config
from bot import strategies
from bot.discipline import Discipline
from bot.exits import ExitManager
from bot.journal import Journal
from bot.model import prob_up


class Engine:
    def __init__(self, exchange, risk, sampler, feed=None, events=None, rules=None, journal=None):
        self.ex = exchange
        self.risk = risk
        self.sampler = sampler            # stores RAW composite prices
        self.feed = feed                  # for basis (None in backtests)
        self.events = events or (lambda *a, **k: None)
        self.rules = rules or Discipline(self.events)
        self.journal = journal or Journal(path=os.devnull, load_history=False)
        self.exits = ExitManager()
        self.mkt = None
        self.strike_proxy = None
        self.quotes = {}                  # side -> (order id, price, placed_at)
        self.cooldown = {}
        self.p_up = None                  # blended estimate the bot trades on
        self.p_model = None               # raw model
        self.last_signal = None
        self.entry_note = "waiting for the first window"
        self.setup_entries = {}
        self.pending = {}                 # strategy -> patient entry order waiting for a fill
        self.bid_log = collections.defaultdict(lambda: collections.deque(maxlen=20))   # strategy -> filled? per bid
        self.auto_off = {}                # strategy -> (day, reason) when auto switched it to instant
        self.auto_day = None
        self.tries = {}                   # strategy -> unfilled patient orders this window
        self.setups = []                  # per-setup checklist for the dashboard
        self.scan_since = {}
        self.last_action = None           # newest entry/exit, for the dashboard animation
        self._action_id = 0
        self._now = None

    # ---------- window lifecycle ----------
    async def set_market(self, mkt):
        if self.mkt:
            await self.ex.cancel_market(self.mkt)
        self.mkt, self.strike_proxy, self.quotes, self.cooldown = mkt, None, {}, {}
        self.setup_entries = {}
        self.scan_since = {}
        self.pending, self.tries = {}, {}
        self.p_up = self.p_model = None
        self.exits.reset()
        open_cost = sum(sum(p.cost.values()) for p in self.ex.positions.values())
        self.risk.set_account(self.ex.balance + open_cost)
        tgt = f"${mkt.strike:,.2f}" if mkt.strike else "not posted yet"
        self.events("window", f"New window {mkt.ticker}. Target {tgt}. Max per trade "
                              f"${self.risk.per_trade_usd():.2f}, per window ${self.risk.per_window_usd():.2f}",
                    ticker=mkt.ticker)

    def _strike(self, now):
        m = self.mkt
        if now < m.open + 1:
            return None
        ours = self.sampler.twap(m.open - 60, m.open)
        if m.strike and ours and self.feed is not None:
            self.feed.learn_basis(m.strike, ours)
            self.events("info", f"Price feed gap vs BRTI: ${self.feed.basis:+.2f}")
        if m.strike:
            basis = self.feed.basis if self.feed is not None else 0.0
            return m.strike - basis
        return ours

    def fair(self, now, raw):
        if self.strike_proxy is None:
            self.strike_proxy = self._strike(now)
            if self.strike_proxy is None:
                return None
        sigma = self.sampler.sigma()
        if not sigma:
            return None
        L = config.TWAP_SECONDS
        left = self.mkt.close - now
        obs = self.sampler.mean_log_ratio(self.mkt.close - L, now, self.strike_proxy) if left < L else None
        return prob_up(math.log(raw / self.strike_proxy), left, sigma * config.VOL_MULT, L, obs)

    @property
    def calibrated(self):
        return self.feed is None or self.feed.calibrated

    def estimate(self, now, raw, books):
        self.p_model = self.fair(now, raw)
        if self.p_model is None:
            self.p_up = None
            return None
        up = books["up"]
        if up.best_bid is not None and up.best_ask is not None and up.best_ask - up.best_bid <= 0.05:
            mid = (up.best_bid + up.best_ask) / 2
            self.p_up = mid + config.MODEL_WEIGHT * (self.p_model - mid)
        else:
            self.p_up = self.p_model
        return self.p_up

    def _on_fill(self, f):
        if self._now is not None:
            f.setdefault("time", self._now)    # engine clock, so backtests and markouts line up
        self.journal.add_fill(f)

    # ---------- main step ----------
    async def step(self, now, raw, books, feed_ok=True):
        if not self.mkt or now >= self.mkt.close:
            return
        self._now = now
        relaxed = (not self.ex.live) and config.PAPER_NONSTOP     # never in demo or live
        self.risk.relaxed = self.rules.relaxed = relaxed
        if relaxed and self.risk.halted and not self.risk.reason.startswith("Out of"):
            self.risk.halted, self.risk.reason = False, ""          # nonstop: clear old stops
        self.ex.on_fill = self._on_fill
        p = self.estimate(now, raw, books)
        self.journal.update_markouts(now, self.mkt.ticker, books)
        if not feed_ok:
            await self.pull_quotes()
            self.entry_note = "price feed stale, standing aside"
            return
        elapsed, left = now - self.mkt.open, self.mkt.close - now

        # 1. exits: always
        pos = self.ex.pos(self.mkt)
        for o in self.exits.check(now, self.mkt, pos, books, left):
            self.events("exit", f"Exit ({o.reason}): buying {o.shares:g} {o.side.title()} up to {o.limit * 100:.1f}¢ to close")
            self.ex.fill_reason = o.reason
            before = self.ex.pos(self.mkt).shares[o.side]
            await self.ex.buy_taker(self.mkt, o, books[o.side])
            got = self.ex.pos(self.mkt).shares[o.side] - before
            if got > 0:
                self._action("exit", o, got, now)

        if self.risk.halted:
            await self.pull_quotes()
            self.entry_note = f"stopped: {self.risk.reason}"
            return
        if not self.calibrated or p is None:
            await self.pull_quotes()
            self.entry_note = "calibrating"
            return

        # forced bet: the bot's best guess once a window (for measuring its win rate). Skips the rules gate.
        if config.ENABLE_FORCED:
            await self._forced_bet(now, p, books, left)

        # 2. setups
        sigma = self.sampler.sigma()
        trend_z = None
        past = self.sampler.price_at(now - config.TREND_LOOKBACK_S)
        if past and sigma:
            trend_z = math.log(raw / past) / (sigma * math.sqrt(config.TREND_LOOKBACK_S))
        cands = []
        if config.ENABLE_MOMENTUM:
            mom = strategies.momentum(self.p_model, books, self.mkt, elapsed, trend_z)
            sides = {o.side for o in mom}
            for side in ("up", "down"):
                ok = self.rules.confirmed(("momentum", self.mkt.ticker, side), side in sides, now, config.MOM_CONFIRM_S)
                if ok:
                    cands += [o for o in mom if o.side == side]
        if config.ENABLE_LATE_FAV:
            cands += strategies.late_favorite(self.p_model, books, self.mkt, left, trend_z)
        if config.ENABLE_LATE:
            cands += strategies.late(p, books, self.mkt, left, self.ex.balance)
        if config.ENABLE_LAG:
            cands += strategies.lag(p, books, self.mkt, elapsed, self.ex.balance)

        # 3. gate
        gate_ok, why = self.rules.can_enter(now, self.risk.account, sigma)
        fallback = await self._manage_pending(now, books, cands, gate_ok)
        cands = [o for o in cands if o.strategy not in self.pending]
        if not gate_ok:
            self.entry_note = why
            if cands:
                self.rules.note_block(why, now)
            await self.pull_quotes()
            return
        self.entry_note = self._idle_note(elapsed, left)

        for o in cands:
            key = (o.strategy, o.side)
            if now < self.cooldown.get(key, 0) and o.strategy not in fallback:
                continue
            if self.setup_entries.get(o.strategy, 0) >= config.MAX_ENTRIES_PER_SETUP:
                continue                                     # this setup already fired this window
            patient = self.entry_mode(o.strategy) == "patient" and o.strategy not in fallback
            if patient and self.tries.get(o.strategy, 0) >= config.ENTRY_MAX_TRIES:
                continue
            other = "down" if o.side == "up" else "up"
            if pos.shares[other] - pos.shares[o.side] >= 1:
                continue                                     # holding the other side: exits decide, not entries
            for check in (self.rules.window_ok(self.mkt.ticker), self.rules.book_ok(books[o.side])):
                if not check[0]:
                    self.rules.note_block(f"{o.strategy}: {check[1]}", now)
                    break
            else:
                # 4. size
                budget = self.risk.trade_budget(self.ex.window_spend(self.mkt), self.ex.balance, elapsed)
                p_win = p if o.side == "up" else 1 - p
                usd = min(budget, strategies.size_usd(p_win, o.limit, self.mkt.fees, self.ex.balance,
                                                      self.risk.per_trade_usd(), sigma))
                bid_px = self._patient_price(books[o.side], o.limit) if patient else None
                if patient and bid_px is None:
                    continue
                unit = bid_px if patient else o.limit + self.mkt.fees.per_share(o.limit)
                shares = math.floor(usd / max(unit, 0.01))
                if shares < self.mkt.min_size:
                    if not self.ex.live and self.ex.balance < o.limit + self.mkt.fees.per_share(o.limit):
                        self.risk.halt("Out of paper money. Press RESET PAPER in Settings to start over.")
                        return
                    self.rules.note_block(f"{o.strategy}: budget too small for one contract", now)
                    continue
                o.shares = shares
                # 5. send
                self.last_signal = f"{o.strategy}: {o.reason}"
                if patient:
                    await self._place_patient(now, o, bid_px, shares)
                    self.cooldown[key] = now + 2
                    continue
                self.events("signal", f"{o.strategy.title()}: buy {shares:g} {o.side.title()} up to "
                                      f"{o.limit * 100:.1f}¢ ({o.reason})")
                self.ex.fill_reason = o.reason
                got = await self.ex.buy_taker(self.mkt, o, books[o.side])
                self.cooldown[key] = now + 5
                if got:
                    self._action("entry", o, got, now)
                    self.setup_entries[o.strategy] = self.setup_entries.get(o.strategy, 0) + 1
                    self.rules.record_entry(self.mkt.ticker, now)
                    self.rules.confirmed(("momentum", self.mkt.ticker, o.side), False, now, 0)   # fresh hold next time
                pos = self.ex.pos(self.mkt)

        if config.ENABLE_MAKER and self.rules.window_ok(self.mkt.ticker)[0]:
            await self._requote(now, p, books, left, elapsed)
        elif self.quotes:
            await self._drop_quotes()

    # ---------- forced bet ----------
    async def _forced_bet(self, now, p, books, left):
        if not (config.LATEFAV_END_S <= left <= config.FORCE_AT_LEFT_S) or self.setup_entries.get("forced") \
                or self.tries.get("forced", 0) >= 3 or now < self.cooldown.get(("forced", "any"), 0):
            return
        side = "up" if p >= 0.5 else "down"
        ask = books[side].best_ask
        if ask is None or ask > config.FORCE_MAX_PRICE:
            self.tries["forced"] = 3
            self.events("info", f"Forced bet skipped: {side} costs {ask * 100:.0f}¢, over the limit" if ask else
                                "Forced bet skipped: no price")
            return
        unit = ask + self.mkt.fees.per_share(ask)
        shares = max(1, math.floor(self.risk.account * config.FORCE_SIZE_PCT / unit))
        if shares * unit > self.ex.balance:
            shares = math.floor(self.ex.balance / unit)
        if shares < 1:
            return
        pw = p if side == "up" else 1 - p
        o = strategies.TakerOrder("forced", side, float(shares), min(0.99, round(ask + config.MAX_SLIPPAGE, 4)), ask,
                                  pw - ask, f"best guess {side} ({pw:.0%}), {left:.0f}s left")
        self.events("signal", f"Forced bet: buy {shares} {side.title()} at about {ask * 100:.0f}¢ ({o.reason})")
        self.ex.fill_reason = o.reason
        got = await self.ex.buy_taker(self.mkt, o, books[side])
        self.cooldown[("forced", "any")] = now + 5
        if got:
            self._action("entry", o, got, now)
            self.setup_entries["forced"] = 1
            self.rules.record_entry(self.mkt.ticker, now)
        else:
            self.tries["forced"] = self.tries.get("forced", 0) + 1

    # ---------- entry style ----------
    def entry_mode(self, strat):
        if config.ENTRY_STYLE != "auto":
            return config.ENTRY_STYLE
        today = time.strftime("%Y-%m-%d", time.localtime(self._now or time.time()))
        if self.auto_day != today:                    # fresh trial every day
            self.auto_day, self.auto_off = today, {}
            self.bid_log.clear()
        return "instant" if strat in self.auto_off else "patient"

    def _bid_markouts(self, strat):
        mos = [f.get("mo30") for f in self.journal.fills
               if f.get("strategy") == strat and not f.get("taker") and f.get("mo30") is not None]
        return mos[-15:]

    def entry_report(self):
        """Per setup: how patient entries are doing, for the dashboard."""
        out = {}
        for strat in ("momentum", "latefav"):
            log = list(self.bid_log.get(strat, []))
            mos = self._bid_markouts(strat)
            mode = self.entry_mode(strat)
            out[strat] = {"mode": mode, "bids": len(log), "filled": sum(log),
                          "fill_rate": round(sum(log) / len(log), 2) if log else None,
                          "after": round(sum(mos) / len(mos), 2) if mos else None,
                          "why": self.auto_off.get(strat, (None, ""))[1]}
        return out

    def _auto_check(self, strat):
        """In auto mode, switch a setup to instant entries for the rest of the day if bidding hurts."""
        if config.ENTRY_STYLE != "auto" or strat in self.auto_off:
            return
        log = list(self.bid_log[strat])
        why = None
        if len(log) >= config.AUTO_MIN_TRIES and sum(log) / len(log) < config.AUTO_MIN_FILL_RATE:
            why = f"only {sum(log)} of the last {len(log)} bids filled"
        else:
            mos = self._bid_markouts(strat)
            if len(mos) >= max(5, config.AUTO_MIN_TRIES // 2) and sum(mos) / len(mos) < -config.AUTO_MAX_ADVERSE * 100:
                why = f"price moved {abs(sum(mos) / len(mos)):.1f}¢ against fills on average"
        if why:
            self.auto_off[strat] = (self.auto_day, why)
            self.events("info", f"Auto: {strat} switched to buying at the ask for today ({why}). "
                                f"It tries bidding again tomorrow.")

    # ---------- patient entries ----------
    def _patient_price(self, book, limit):
        """Join the bid, or step one tick ahead of it when the spread allows. Never at the ask."""
        bid, ask = book.best_bid, book.best_ask
        if ask is None:
            return None
        if bid is None:
            px = ask - self.mkt.tick_at(ask)
        else:
            step = self.mkt.tick_at(bid)
            px = bid + step if bid + step < ask - 1e-9 else bid
        px = min(px, limit, ask - self.mkt.tick_at(ask))
        px = self.mkt.floor_price(px)
        return px if 0 < px < ask - 1e-9 else None

    async def _place_patient(self, now, o, px, shares):
        pos = self.ex.pos(self.mkt)
        oid = await self.ex.place_bid(self.mkt, o.side, px, shares, strategy=o.strategy, reason=o.reason,
                                      ttl=config.ENTRY_WAIT_S + 3)
        if oid is None:
            return
        self.pending[o.strategy] = {"oid": oid, "side": o.side, "price": px, "shares": shares, "limit": o.limit,
                                    "placed": now, "moved": now, "base": pos.shares[o.side], "counted": 0.0,
                                    "reason": o.reason}
        self.events("signal", f"{o.strategy.title()}: bid {shares:g} {o.side.title()} at {px * 100:.1f}¢, "
                              f"waiting up to {config.ENTRY_WAIT_S}s ({o.reason})")

    def _pending_filled(self, pe):
        return self.ex.pos(self.mkt).shares[pe["side"]] - pe["base"]

    def _count_fill(self, strat, pe, now):
        filled = self._pending_filled(pe)
        new = filled - pe["counted"]
        if new < 1e-9:
            return
        if not pe["counted"]:
            self.setup_entries[strat] = self.setup_entries.get(strat, 0) + 1
            self.rules.record_entry(self.mkt.ticker, now)
            self.rules.confirmed(("momentum", self.mkt.ticker, pe["side"]), False, now, 0)
        pe["counted"] = filled
        self._action_id += 1
        self.last_action = {"id": self._action_id, "t": now, "kind": "entry", "side": pe["side"], "shares": round(filled, 2),
                            "price": pe["price"], "cost": round(filled * pe["price"], 2), "strategy": strat, "why": "",
                            "maker": True}

    async def _close_pending(self, strat, now, why):
        pe = self.pending.pop(strat, None)
        if not pe:
            return
        if pe["oid"] in self.ex.orders:
            await self.ex.cancel(pe["oid"])
        self._count_fill(strat, pe, now)
        self.bid_log[strat].append(bool(pe["counted"]))
        self._auto_check(strat)
        if not pe["counted"]:
            self.tries[strat] = self.tries.get(strat, 0) + 1
            self.cooldown[(strat, pe["side"])] = now + 3              # brief pause before trying again
            self.events("info", f"{strat.title()}: bid at {pe['price'] * 100:.1f}¢ not filled ({why})")

    async def _manage_pending(self, now, books, cands, gate_ok):
        """Check patient orders: book fills, follow the bid up, cancel when stale. Returns setups that
        should buy at the ask instead (only when ENTRY_FALLBACK_TAKER is on)."""
        fallback = set()
        live = {o.strategy: o for o in cands}
        for strat, pe in list(self.pending.items()):
            self._count_fill(strat, pe, now)
            alive = pe["oid"] in self.ex.orders
            o = live.get(strat)
            still = o is not None and o.side == pe["side"]
            expired = now - pe["placed"] >= config.ENTRY_WAIT_S
            done = pe["counted"] >= pe["shares"] - 1e-9
            if not alive or done or expired or not still or not gate_ok:
                why = "filled" if done else "timed out" if expired else "signal gone" if not still else "rules said stop" if not gate_ok else "order ended"
                await self._close_pending(strat, now, why)
                if (expired and still and gate_ok and not pe["counted"] and config.ENTRY_FALLBACK_TAKER):
                    fallback.add(strat)
                continue
            new_px = self._patient_price(books[pe["side"]], pe["limit"])     # follow a rising bid
            if new_px is not None and new_px > pe["price"] + 1e-9 and now - pe["moved"] >= 2:
                left = pe["shares"] - pe["counted"]
                await self.ex.cancel(pe["oid"])
                self._count_fill(strat, pe, now)
                left = pe["shares"] - pe["counted"]
                oid = await self.ex.place_bid(self.mkt, pe["side"], new_px, math.floor(left), strategy=strat,
                                              reason=pe["reason"], ttl=config.ENTRY_WAIT_S + 3) if left >= 1 else None
                if oid is None:
                    self.pending.pop(strat, None)
                    continue
                pe.update(oid=oid, price=new_px, moved=now)
        return fallback

    def _action(self, kind, o, shares, now):
        self._action_id += 1
        strat = o.strategy.split(":")[-1] if kind == "exit" else o.strategy
        why = o.strategy.split(":")[0].replace("exit-", "") if kind == "exit" else ""
        self.last_action = {"id": self._action_id, "t": now, "kind": kind, "side": o.side, "shares": shares,
                            "price": o.avg_price, "cost": round(shares * o.avg_price, 2), "strategy": strat, "why": why}

    # ---------- setup checklists (shown on the dashboard, also while stopped) ----------
    def scan(self, now, raw, books, trading):
        """Fill self.setups with each setup's live checklist. Doesn't trade."""
        out = []
        m = self.mkt
        if not m or now >= m.close or books is None:
            self.setups = out
            return out
        p = self.p_model
        elapsed, left = now - m.open, m.close - now
        sigma = self.sampler.sigma()
        trend_z = None
        past = self.sampler.price_at(now - config.TREND_LOOKBACK_S)
        if past and sigma and raw:
            trend_z = math.log(raw / past) / (sigma * math.sqrt(config.TREND_LOOKBACK_S))
        side = None if p is None else ("up" if p >= 0.5 else "down")
        ps = None if p is None else (p if side == "up" else 1 - p)
        ask = books[side].best_ask if side else None
        tz = None if trend_z is None or side is None else (trend_z if side == "up" else -trend_z)
        gate_ok, gate_why = (True, "")
        if trading:
            gate_ok, gate_why = self.rules.can_enter(now, self.risk.account, sigma)
            if gate_ok:
                gate_ok, gate_why = self.rules.window_ok(m.ticker)
        book_ok = self.rules.book_ok(books[side]) if side else (False, "no prices")

        def card(key, name, enabled, t_open, t_detail, checks, hold=0):
            c = {"key": key, "name": name, "side": side, "ask": ask, "p": ps, "progress": 0.0,
                 "checks": [{"label": l, "ok": bool(ok), "val": v} for l, ok, v in checks]}
            if not enabled:
                c.update(state="off", detail="turned off in Settings")
            elif key in self.pending:
                pe = self.pending[key]
                c.update(state="pending", side=pe["side"],
                         detail=f"bid {pe['shares']:g} at {pe['price'] * 100:.0f}¢, "
                                f"{max(0, config.ENTRY_WAIT_S - (now - pe['placed'])):.0f}s left to fill")
            elif self.setup_entries.get(key, 0) >= config.MAX_ENTRIES_PER_SETUP:
                c.update(state="in", detail="bought this window")
            elif not t_open:
                c.update(state="closed", detail=t_detail)
            elif not all(x["ok"] for x in c["checks"]):
                miss = next(x["label"] for x in c["checks"] if not x["ok"])
                c.update(state="watching", detail=f"waiting for: {miss.lower()}")
                self.scan_since.pop(key, None)
            else:
                first = self.scan_since.setdefault(key, now)
                held = now - first
                c["progress"] = 1.0 if not hold else min(1.0, held / hold)
                if hold and held < hold:
                    c.update(state="confirming", detail=f"holding {held:.0f}s of {hold}s")
                elif trading and not gate_ok:
                    c.update(state="blocked", detail=gate_why)
                elif self.entry_mode(key) == "patient":
                    px = self._patient_price(books[side], 0.99)
                    c.update(state="go", detail=f"bid {side.upper()} at {px * 100:.0f}¢ (no fee)" if px else
                             f"buy {side.upper()} near {ask * 100:.0f}¢")
                else:
                    c.update(state="go", detail=f"buy {side.upper()} up to {min(ask + config.MAX_SLIPPAGE, 0.99) * 100:.0f}¢")
            if c["state"] not in ("go", "confirming", "pending"):
                if c["state"] != "watching":
                    self.scan_since.pop(key, None)
            return c

        if p is not None:
            fee = m.fees.per_share(ask) if ask is not None else 0
            out.append(card("momentum", "Momentum", config.ENABLE_MOMENTUM,
                            config.MOM_START_MIN * 60 <= elapsed <= config.MOM_END_MIN * 60,
                            (f"opens at minute {config.MOM_START_MIN}" if elapsed < config.MOM_START_MIN * 60
                             else "done for this window"),
                            [(f"Clear lead (bot ≥ {strategies.phi(config.MOM_Z):.0%})", ps >= strategies.phi(config.MOM_Z), f"{ps:.0%}"),
                             (f"Price {config.MOM_MIN_PRICE * 100:.0f}–{config.MOM_MAX_PRICE * 100:.0f}¢",
                              ask is not None and config.MOM_MIN_PRICE <= ask <= config.MOM_MAX_PRICE,
                              f"{ask * 100:.0f}¢" if ask is not None else "–"),
                             ("Worth it after the fee", ask is not None and ps - ask - fee >= config.MOM_MIN_EDGE,
                              f"{(ps - ask - fee) * 100:+.1f}¢" if ask is not None else "–"),
                             ("BTC moving its way", tz is None or tz >= 0, "–" if tz is None else f"{tz:+.1f}σ"),
                             ("Not a spike", tz is None or tz <= config.MOM_SPIKE_Z, ""),
                             ("Tight spread, enough contracts", book_ok[0], "" if book_ok[0] else book_ok[1])],
                            hold=config.MOM_CONFIRM_S))
            out.append(card("latefav", "Late favorite", config.ENABLE_LATE_FAV,
                            config.LATEFAV_END_S <= left <= config.LATEFAV_START_S,
                            (f"opens with {config.LATEFAV_START_S // 60} min left" if left > config.LATEFAV_START_S
                             else "done for this window"),
                            [(f"Price {config.LATEFAV_MIN_PRICE * 100:.0f}–{config.LATEFAV_MAX_PRICE * 100:.0f}¢",
                              ask is not None and config.LATEFAV_MIN_PRICE <= ask <= config.LATEFAV_MAX_PRICE,
                              f"{ask * 100:.0f}¢" if ask is not None else "–"),
                             (f"Bot very sure (≥ {strategies.phi(config.LATEFAV_Z):.0%})", ps >= strategies.phi(config.LATEFAV_Z), f"{ps:.0%}"),
                             ("Lead not shrinking fast", tz is None or tz >= -config.LATEFAV_MAX_AGAINST_Z,
                              "–" if tz is None else f"{tz:+.1f}σ"),
                             ("Tight spread, enough contracts", book_ok[0], "" if book_ok[0] else book_ok[1])]))
            if config.ENABLE_FORCED:
                fa = books[side].best_ask if side else None
                out.append(card("forced", "Forced bet", True,
                                config.LATEFAV_END_S <= left <= config.FORCE_AT_LEFT_S,
                                (f"bets with {config.FORCE_AT_LEFT_S // 60}:{config.FORCE_AT_LEFT_S % 60:02d} left" if left > config.FORCE_AT_LEFT_S
                                 else "done for this window"),
                                [(f"Best guess: {side.upper()} ({ps:.0%})", True, ""),
                                 (f"Price at most {config.FORCE_MAX_PRICE * 100:.0f}¢", fa is not None and fa <= config.FORCE_MAX_PRICE,
                                  f"{fa * 100:.0f}¢" if fa is not None else "–")]))
        self.setups = out
        return out

    def _idle_note(self, elapsed, left):
        notes = []
        if config.ENABLE_MOMENTUM:
            if elapsed < config.MOM_START_MIN * 60:
                notes.append(f"momentum opens at minute {config.MOM_START_MIN}")
            elif elapsed <= config.MOM_END_MIN * 60:
                notes.append("momentum: watching")
        if config.ENABLE_LATE_FAV:
            if left > config.LATEFAV_START_S:
                notes.append(f"late favorite opens with {config.LATEFAV_START_S // 60} min left")
            elif left >= config.LATEFAV_END_S:
                notes.append("late favorite: watching")
        return "; ".join(notes) or "no setup active right now"

    # ---------- maker ----------
    async def pull_quotes(self):
        await self._drop_quotes()
        for strat in list(self.pending):
            await self._close_pending(strat, self._now or 0, "standing aside")

    async def _drop_quotes(self):
        for oid, _, _ in self.quotes.values():
            await self.ex.cancel(oid)
        self.quotes = {}

    async def _requote(self, now, p, books, left, elapsed):
        pos = self.ex.pos(self.mkt)
        want = {q.side: q for q in strategies.maker_quotes(
            p, books, self.mkt, pos.shares["up"], pos.shares["down"], left, elapsed,
            max_usd=self.risk.per_trade_usd())}
        for side in ("up", "down"):
            cur = self.quotes.get(side)
            q = want.get(side)
            alive = cur and cur[0] in self.ex.orders
            if alive and q and abs(cur[1] - q.price) < 1e-9:
                continue
            if alive and q and now - cur[2] < config.MAKER_MIN_REQUOTE_S:
                fair = p if side == "up" else 1 - p
                if cur[1] < fair:
                    continue
            if cur:
                await self.ex.cancel(cur[0])
                self.quotes.pop(side, None)
            if q:
                budget = self.risk.trade_budget(self.ex.window_spend(self.mkt), self.ex.balance, elapsed)
                size = min(q.shares, math.floor(budget / q.price))
                if size >= self.mkt.min_size:
                    self.ex.fill_reason = "maker bid"
                    oid = await self.ex.place_bid(self.mkt, side, q.price, size)
                    if oid is not None:
                        self.quotes[side] = (oid, q.price, now)
