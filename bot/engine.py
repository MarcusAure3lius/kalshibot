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
from bot import strategies, ta
from bot.discipline import Discipline
from bot.exits import ExitManager, entry_strategy
from bot.journal import Journal
from bot.model import prob_up


PAPER_FLAG = {"scalper": "SCALPER_PAPER", "momentum": "MOMENTUM_PAPER", "latefav": "LATEFAV_PAPER", "midfav": "MIDFAV_PAPER",
              "forced": "FORCED_PAPER"}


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
        self.tp_orders = {}               # lot side -> resting take-profit bid on the other side
        self.tp_last = {}
        self.bid_log = collections.defaultdict(lambda: collections.deque(maxlen=20))   # strategy -> filled? per bid
        self.auto_off = {}                # strategy -> (day, reason) when auto switched it to instant
        self.auto_day = None
        self.tries = {}                   # strategy -> unfilled patient orders this window
        self.setups = []                  # per-setup checklist for the dashboard
        self.scan_since = {}
        self.ta = None                    # latest technical-analysis reading
        self.last_action = None           # newest entry/exit, for the dashboard animation
        self._action_id = 0
        self._now = None
        self.mid_hist = collections.deque(maxlen=400)   # (time, Up mid) for mid favorite's price-rise check
        self._ctx = None
        self.twin = False                 # the paper twin: runs only the setups switched to paper money
        self.partner = None               # on the main engine: its paper twin

    # ---------- which engine trades which setup ----------
    def paper_flag(self, key):
        return bool(getattr(config, PAPER_FLAG[key], False)) if key in PAPER_FLAG else False

    def _runs(self, key):
        """The main engine trades a setup unless it is on paper money while the bot is live; the twin trades
        only those. In paper mode the main engine runs everything."""
        flagged = self.paper_flag(key)
        return flagged if self.twin else not (flagged and self.ex.live)

    def _owner(self, key):
        """The engine that actually trades this setup right now (its entries and orders feed the dashboard card)."""
        if not self.twin and self.partner is not None and self.ex.live and self.paper_flag(key):
            return self.partner
        return self

    # ---------- window lifecycle ----------
    async def set_market(self, mkt):
        if self.mkt:
            await self.ex.cancel_market(self.mkt)
        self.mkt, self.strike_proxy, self.quotes, self.cooldown = mkt, None, {}, {}
        self.setup_entries = {}
        self.scan_since = {}
        self.pending, self.tries = {}, {}
        self.tp_orders, self.tp_last = {}, {}
        self.p_up = self.p_model = None
        self.mid_hist.clear()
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

    def _snap_context(self, now, raw, books):
        """Remember the trade-quality readings at this instant, so a fill in this step can be
        logged with the value, timing and market conditions it happened in."""
        sigma = self.sampler.sigma()
        left = self.mkt.close - now
        self._ctx = {"now": now, "raw": raw, "books": books, "left": left,
                     "p_up": self.p_up, "p_model": self.p_model,
                     "vol_bp": round(sigma * config.VOL_MULT * 1e4, 2) if sigma else None,
                     "dist_bp": round((raw - self.strike_proxy) / self.strike_proxy * 1e4, 1)
                     if self.strike_proxy else None}

    def _on_fill(self, f):
        if self._now is not None:
            f.setdefault("time", self._now)    # engine clock, so backtests and markouts line up
        self._attach_context(f)
        self.journal.add_fill(f)

    def _attach_context(self, f):
        c = getattr(self, "_ctx", None)
        if not c:
            return
        side = f["side"]
        book = c["books"][side] if c.get("books") else None
        p_up = c.get("p_up")
        p_side = None if p_up is None else (p_up if side == "up" else 1 - p_up)
        ask = book.best_ask if book else None
        bid = book.best_bid if book else None
        lt = time.localtime(f.get("time", c["now"]))
        f.setdefault("mins_left", round(c["left"] / 60, 2) if c.get("left") is not None else None)
        f.setdefault("p_side", round(p_side, 3) if p_side is not None else None)
        f.setdefault("kalshi", round(ask, 2) if ask is not None else None)
        f.setdefault("edge", round(p_side - f["price"], 3) if p_side is not None else None)
        f.setdefault("vol_bp", c.get("vol_bp"))
        f.setdefault("spread", round(ask - bid, 3) if ask is not None and bid is not None else None)
        f.setdefault("dist_bp", c.get("dist_bp"))
        f.setdefault("hour", lt.tm_hour)
        f.setdefault("weekday", lt.tm_wday)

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
        ub, ua = books["up"].best_bid, books["up"].best_ask
        if ub is not None and ua is not None:
            self.mid_hist.append((now, (ub + ua) / 2))
        self.journal.update_markouts(now, self.mkt.ticker, books)
        self._snap_context(now, raw, books)
        if not feed_ok:
            await self.pull_quotes()
            self.entry_note = "price feed stale, standing aside"
            return
        elapsed, left = now - self.mkt.open, self.mkt.close - now

        # 1. exits: always
        await self._manage_tp(now, books, left)
        pos = self.ex.pos(self.mkt)
        exits = self.exits.hard_stops(now, self.mkt, pos, books)
        hard = {o.side for o in exits}                   # a hard stop wins over any other exit for that lot
        exits += [o for o in self.exits.check(now, self.mkt, pos, books, left, resting_tp=set(self.tp_orders))
                  if o.side not in hard]
        for o in exits:
            lot = "down" if o.side == "up" else "up"
            if lot in self.tp_orders:                    # a stop is closing this lot: pull its take-profit bid first
                await self._cancel_tp(lot)
                if self.ex.live:
                    await self.ex.sync()                 # book anything the bid filled before the cancel
                n, _ = self.exits.unrealized(self.ex.pos(self.mkt), lot, books, self.mkt.fees)
                o.shares = float(min(int(o.shares), int(n)))
                if o.shares < 1:
                    continue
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
        early = elapsed < config.EARLIEST_ENTRY_MIN * 60
        scalper_on = config.ENABLE_SCALPER and self._runs("scalper")
        if early and not scalper_on:
            await self.pull_quotes()
            self.entry_note = f"no new buys before minute {config.EARLIEST_ENTRY_MIN}"
            return

        # forced bet: the bot's best guess once a window (for measuring its win rate). Skips the rules gate.
        if config.ENABLE_FORCED and self._runs("forced") and not early:
            await self._forced_bet(now, p, books, left)

        # 2. setups
        sigma = self.sampler.sigma()
        trend_z = None
        past = self.sampler.price_at(now - config.TREND_LOOKBACK_S)
        if past and sigma:
            trend_z = math.log(raw / past) / (sigma * math.sqrt(config.TREND_LOOKBACK_S))
        self.ta = ta.snapshot(self.sampler, now, raw, sigma)
        cands = []
        if scalper_on:
            cands += strategies.early_scalper(books, self.mkt, left)
        if config.ENABLE_MOMENTUM and self._runs("momentum") and not early:
            mom = strategies.momentum(self.p_model, books, self.mkt, elapsed, trend_z)
            sides = {o.side for o in mom}
            for side in ("up", "down"):
                ok = self.rules.confirmed(("momentum", self.mkt.ticker, side), side in sides, now, config.MOM_CONFIRM_S)
                if ok:
                    cands += [o for o in mom if o.side == side]
        if config.ENABLE_LATE_FAV and self._runs("latefav") and not early:
            cands += strategies.late_favorite(self.p_model, books, self.mkt, left, trend_z)
        if config.ENABLE_MIDFAV and self._runs("midfav") and not early:
            mf = strategies.mid_favorite(books, self.mkt, left)
            if config.MIDFAV_CONFIDENCE:                # optional: price rose into the range, BTC calm
                mf = [o for o in mf if all(ok for _, ok, _ in self.midfav_confidence(now, o.side, books))]
            in_range = {o.side for o in mf}
            for side in ("up", "down"):               # in range for MIDFAV_CONFIRM_S straight; leaving resets it
                if self.rules.confirmed(("midfav", self.mkt.ticker, side), side in in_range, now, config.MIDFAV_CONFIRM_S):
                    cands += [o for o in mf if o.side == side]
        if config.ENABLE_LATE and not self.twin and not early:
            cands += strategies.late(p, books, self.mkt, left, self.ex.balance)
        if config.ENABLE_LAG and not self.twin and not early:
            cands += strategies.lag(p, books, self.mkt, elapsed, self.ex.balance)

        # 3. gate
        gate_ok, why = self.rules.can_enter(now, self.risk.account, sigma)
        if not gate_ok and any(o.strategy == "midfav" for o in cands) and self.rules.can_enter(now, self.risk.account, None)[0]:
            gate_ok = True                                   # only the volatility filter said no: mid favorite ignores it
            cands = [o for o in cands if o.strategy == "midfav"]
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
            if o.strategy == "midfav" and (self.setup_entries.get("midfav") or
                                           any(s == "midfav" for s, _ in pos.side_strategy)):
                continue                                     # mid favorite: once per window, even after a take-profit
            patient = self.entry_mode(o.strategy) == "patient" and o.strategy not in fallback
            if patient and self.tries.get(o.strategy, 0) >= config.ENTRY_MAX_TRIES:
                continue
            other = "down" if o.side == "up" else "up"
            if pos.shares[other] - pos.shares[o.side] >= 1:
                continue                                     # holding the other side: exits decide, not entries
            if o.strategy == "momentum" or (o.strategy == "latefav" and config.TA_APPLY_LATEFAV):
                stretched = ta.overextended(o.side, self.ta)
                if stretched:
                    self.rules.note_block(f"{o.strategy}: {stretched}", now)
                    continue
            checks = (self.rules.window_ok(self.mkt.ticker),) if o.strategy == "midfav" else \
                (self.rules.window_ok(self.mkt.ticker), self.rules.book_ok(books[o.side]))
            for check in checks:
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
                if o.strategy == "midfav":                   # fixed contracts, or a share of the account
                    room = self.risk.room(self.ex.window_spend(self.mkt), self.ex.balance)
                    if config.MIDFAV_SIZE_PCT > 0:
                        want = math.floor(config.MIDFAV_SIZE_PCT * self.risk.account / max(unit, 0.01))
                        n = min(max(1, want), math.floor(room / max(unit, 0.01)))   # never past the window budget
                    else:
                        n = max(1, int(config.MIDFAV_CONTRACTS))
                        if n * unit > room + 1e-9:
                            self.rules.note_block("midfav: not enough room in this window's budget", now)
                            continue
                    if n < 1:
                        self.rules.note_block("midfav: not enough room in this window's budget", now)
                        continue
                    shares = n
                if config.ONE_CONTRACT_ONLY:
                    shares = min(shares, 1)
                if shares < self.mkt.min_size and config.MIN_ONE_CONTRACT:
                    one = max(1, math.ceil(self.mkt.min_size))          # small account: one contract if it fits
                    if one * unit <= self.risk.room(self.ex.window_spend(self.mkt), self.ex.balance) + 1e-9:
                        shares = one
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

        if config.ENABLE_MAKER and not self.twin and self.rules.window_ok(self.mkt.ticker)[0]:
            await self._requote(now, p, books, left, elapsed)
        elif self.quotes:
            await self._drop_quotes()

    # ---------- forced bet ----------
    async def _forced_bet(self, now, p, books, left):
        if not (config.LATEFAV_END_S <= left <= config.FORCE_AT_LEFT_S) or self.setup_entries.get("forced") \
                or self.tries.get("forced", 0) >= 3 or now < self.cooldown.get(("forced", "any"), 0):
            return
        # only if nothing was bought this window, by any real setup or already held
        pos = self.ex.pos(self.mkt)
        if pos.shares["up"] or pos.shares["down"] or any(self.setup_entries.get(s) for s in ("momentum", "latefav", "midfav")):
            return
        up_mid = ((books["up"].best_bid or 0) + (books["up"].best_ask or 0)) / 2   # the market favorite = the pricier side
        side = "up" if up_mid >= 0.5 else "down"
        ask = books[side].best_ask
        if ask is None:
            return
        if ask > config.FORCE_MAX_PRICE:
            self.tries["forced"] = 3
            self.events("info", f"Late Backup skipped: {side} costs {ask * 100:.0f}¢, over {config.FORCE_MAX_PRICE * 100:.0f}¢")
            return
        inband = ask >= config.FORCE_MIN_PRICE                                     # favorite sitting in 85-95¢
        if not self.rules.confirmed(("forced", self.mkt.ticker, side), inband, now, config.FORCE_CONFIRM_S):
            return                                                                 # wait for it to hold the range
        unit = ask + self.mkt.fees.per_share(ask)
        shares = max(1, math.floor(self.risk.account * config.FORCE_SIZE_PCT / unit))
        if config.ONE_CONTRACT_ONLY:
            shares = 1
        if shares * unit > self.ex.balance:
            shares = math.floor(self.ex.balance / unit)
        if shares < 1:
            return
        pw = p if side == "up" else 1 - p
        o = strategies.TakerOrder("forced", side, float(shares), min(0.99, round(ask + config.MAX_SLIPPAGE, 4)), ask,
                                  pw - ask, f"backup favorite {side} at {ask * 100:.0f}¢, {left:.0f}s left")
        self.events("signal", f"Late Backup: buy {shares} {side.title()} at about {ask * 100:.0f}¢ ({o.reason})")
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
        for strat in ("momentum", "latefav", "midfav"):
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
                                      ttl=config.ENTRY_WAIT_S + 3, now=now)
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
        if self.ex.live:
            await self.ex.sync()                 # Kalshi may have filled it just before the cancel: check first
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
                if self.ex.live:
                    await self.ex.sync()
                self._count_fill(strat, pe, now)
                left = pe["shares"] - pe["counted"]
                oid = await self.ex.place_bid(self.mkt, pe["side"], new_px, math.floor(left), strategy=strat,
                                              reason=pe["reason"], ttl=config.ENTRY_WAIT_S + 3, now=now) if left >= 1 else None
                if oid is None:
                    self.pending.pop(strat, None)
                    continue
                pe.update(oid=oid, price=new_px, moved=now)
        return fallback

    # ---------- resting take-profit ----------
    async def _cancel_tp(self, lot):
        cur = self.tp_orders.pop(lot, None)
        if cur and cur["oid"] in self.ex.orders:
            await self.ex.cancel(cur["oid"])

    async def _manage_tp(self, now, books, left):
        """Keep one post-only bid on the opposite side of each open lot, at the price that locks in
        TAKE_PROFIT. It pays no fee and no spread, unlike buying the ask once the target is hit."""
        pos = self.ex.pos(self.mkt)
        for lot in ("up", "down"):
            other = "down" if lot == "up" else "up"
            cur = self.tp_orders.get(lot)
            if cur and cur["oid"] in self.ex.orders and not self.ex.live:
                self.ex.cross_fill(cur["oid"], books[other])           # paper: the ask came down to our bid
            if cur and cur["oid"] not in self.ex.orders:               # filled, expired or canceled
                self.tp_orders.pop(lot, None)
                cur = None
            pos = self.ex.pos(self.mkt)
            want = None
            open_n = int(pos.shares[lot] - pos.shares[other] + 1e-9)
            strat = entry_strategy(pos, lot)
            held = (strat == "latefav" and not config.EXIT_LATE_FAV) or strat in ("forced", "midfav")
            own = None                                     # the value its side must reach, for setups with their own take-profit
            if strat == "midfav" and config.MIDFAV_TAKE_PROFIT > 0:
                own = config.MIDFAV_TAKE_PROFIT
            elif strat == "scalper" and config.ES_TAKE_PROFIT > 0 and pos.shares[lot] > 0:
                own = min(0.99, pos.cost[lot] / pos.shares[lot] + config.ES_TAKE_PROFIT)
            if own is not None and open_n >= 1 and left > 10:
                # its own take-profit: close once its side is worth `own`, whatever ENABLE_EXITS says
                px = self.mkt.floor_price(1 - own + 1e-9)
                ask = books[other].best_ask
                if ask is not None and ask <= px + 1e-9:          # already there (price jumped past the bid)
                    if cur:
                        await self._cancel_tp(lot)
                        if self.ex.live:
                            await self.ex.sync()
                            pos = self.ex.pos(self.mkt)
                            open_n = int(pos.shares[lot] - pos.shares[other] + 1e-9)
                    if open_n >= 1 and now - self.tp_last.get(lot, 0) >= 2:
                        self.tp_last[lot] = now
                        o = strategies.TakerOrder("exit-take-profit:midfav", other, float(open_n),
                                                  min(0.99, round(ask + config.MAX_SLIPPAGE, 4)), ask, 0.0,
                                                  f"take-profit: {lot} reached {(1 - ask) * 100:.0f}¢")
                        self.ex.fill_reason = o.reason
                        got = await self.ex.buy_taker(self.mkt, o, books[other])
                        if got:
                            self._action("exit", o, got, now)
                            self.events("exit", f"{'Early Scalper' if strat == 'scalper' else 'Mid Entry'} take-profit: {lot.title()} reached "
                                                f"{(1 - ask) * 100:.0f}¢, closed {got:g}")
                    continue
                if px >= 0.001:
                    want = (px, open_n, strat)
            elif (config.ENABLE_EXITS and config.EXIT_MAKER_TP and config.TAKE_PROFIT > 0 and open_n >= 1
                    and pos.shares[lot] > 0 and not held and left > 10):
                avg = pos.cost[lot] / pos.shares[lot]
                px = self.mkt.floor_price(1 - avg - config.TAKE_PROFIT)
                ask = books[other].best_ask
                if 0.01 <= px < 1 and (ask is None or px < ask - 1e-9):
                    want = (px, open_n, strat)
            # Universal 99¢ take-profit: every open lot gets a resting bid that closes it once its
            # side reaches TP_PRICE. Applied where the +$TAKE_PROFIT exit can't (strong favorites,
            # whose +10¢ target is unreachable) or doesn't run (held setups), so it never shadows the
            # existing exit. Mid Entry uses its own branch above.
            if config.TP_PRICE > 0 and strat not in ("midfav", "scalper") and open_n >= 1 and pos.shares[lot] > 0 and left > 10:
                avg = pos.cost[lot] / pos.shares[lot]
                if held or avg > config.TP_PRICE - config.TAKE_PROFIT:
                    tp_px = self.mkt.floor_price(1 - config.TP_PRICE + 1e-9)
                    if tp_px >= 0.001 and (want is None or tp_px > want[0]):
                        want = (tp_px, open_n, strat)
            if cur:
                left_n = self.ex.orders[cur["oid"]]["left"]
                if want and abs(cur["price"] - want[0]) < 1e-9 and abs(left_n - want[1]) < 1e-9:
                    continue
                await self._cancel_tp(lot)
                if self.ex.live:
                    continue                                           # re-place after the next fill sync
            if want and now - self.tp_last.get(lot, 0) >= 2:
                self.tp_last[lot] = now
                px, n, strat = want
                if strat == "midfav":
                    reason = f"take-profit: closes the {lot} lot once it's worth {(1 - px) * 100:.0f}¢"
                    note = f"(closes the {lot.title()} lot once it's worth {(1 - px) * 100:.0f}¢)"
                else:
                    reason = f"take-profit: closes the {lot} lot once it's worth {(1 - px) * 100:.0f}¢"
                    note = f"(closes the {lot.title()} lot once it's worth {(1 - px) * 100:.0f}¢)"
                self.ex.fill_reason = reason
                oid = await self.ex.place_bid(self.mkt, other, px, n, strategy=f"exit-take-profit:{strat or lot}",
                                              reason=reason, ttl=config.QUOTE_TTL_S, now=now)
                if oid is not None:
                    self.tp_orders[lot] = {"oid": oid, "price": px}
                    self.events("exit", f"Take-profit bid: {n} {other.title()} at {px * 100:.1f}¢ {note}")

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
        pos = self.ex.pos(m)
        p = self.p_model
        elapsed, left = now - m.open, m.close - now
        sigma = self.sampler.sigma()
        snap = ta.snapshot(self.sampler, now, raw, sigma) if raw else None
        trend_z = None
        past = self.sampler.price_at(now - config.TREND_LOOKBACK_S)
        if past and sigma and raw:
            trend_z = math.log(raw / past) / (sigma * math.sqrt(config.TREND_LOOKBACK_S))
        side = None if p is None else ("up" if p >= 0.5 else "down")
        ps = None if p is None else (p if side == "up" else 1 - p)
        ask = books[side].best_ask if side else None
        tz = None if trend_z is None or side is None else (trend_z if side == "up" else -trend_z)
        gate_ok, gate_why = (True, "")
        if trading and not self.calibrated:
            nxt = time.strftime("%I:%M %p", time.localtime((int(now) // 900 + 1) * 900)).lstrip("0")
            gate_ok, gate_why = False, f"calibrating: buys start with the {nxt} window"
        elif trading:
            gate_ok, gate_why = self.rules.can_enter(now, self.risk.account, sigma)
            if gate_ok:
                gate_ok, gate_why = self.rules.window_ok(m.ticker)
        book_ok = self.rules.book_ok(books[side]) if side else (False, "no prices")

        def card(key, name, enabled, t_open, t_detail, checks, hold=0, sd=None):
            cs, ca = (sd, books[sd].best_ask) if sd else (side, ask)     # this card's side and ask
            own = self._owner(key)
            c = {"key": key, "name": name, "side": cs, "ask": ca, "p": ps if not sd else None, "progress": 0.0,
                 "paper": self.paper_flag(key),
                 "checks": [{"label": l, "ok": bool(ok), "val": v} for l, ok, v in checks]}
            if not enabled:
                c.update(state="off", detail="turned off in Settings")
            elif key in own.pending:
                pe = own.pending[key]
                c.update(state="pending", side=pe["side"],
                         detail=f"bid {pe['shares']:g} at {pe['price'] * 100:.0f}¢, "
                                f"{max(0, config.ENTRY_WAIT_S - (now - pe['placed'])):.0f}s left to fill")
            elif own.setup_entries.get(key, 0) >= config.MAX_ENTRIES_PER_SETUP:
                c.update(state="in", detail="bought this window")
            elif not t_open or (elapsed < config.EARLIEST_ENTRY_MIN * 60 and key != "scalper"):
                c.update(state="closed", detail=t_detail if t_open else f"no buys before minute {config.EARLIEST_ENTRY_MIN}")
            elif not all(x["ok"] for x in c["checks"]):
                miss = next(x["label"] for x in c["checks"] if not x["ok"])
                c.update(state="watching", detail=f"waiting for: {miss.lower()}")
                self.scan_since.pop(key, None)
            else:
                first = self.scan_since.setdefault(key, now)
                held = now - first
                c["progress"] = 1.0 if not hold else min(1.0, held / hold)
                if trading and not self.calibrated:          # nothing is bought until calibrated: no countdown
                    c.update(state="blocked", detail=gate_why, progress=0.0)
                elif hold and held < hold:
                    c.update(state="confirming", detail=f"holding {held:.0f}s of {hold}s")
                elif trading and not gate_ok:
                    c.update(state="blocked", detail=gate_why)
                elif self.entry_mode(key) == "patient":
                    px = self._patient_price(books[cs], 0.99)
                    c.update(state="go", detail=f"bid {cs.upper()} at {px * 100:.0f}¢ (no fee)" if px else
                             f"buy {cs.upper()} near {ca * 100:.0f}¢")
                else:
                    c.update(state="go", detail=f"buy {cs.upper()} up to {min(ca + config.MAX_SLIPPAGE, 0.99) * 100:.0f}¢")
            if c["state"] not in ("go", "confirming", "pending"):
                if c["state"] != "watching":
                    self.scan_since.pop(key, None)
            return c

        sc_side = next((s for s in ("up", "down") if books[s].best_ask is not None
                        and config.ES_MIN_PRICE - 1e-9 <= books[s].best_ask <= config.ES_MAX_PRICE + 1e-9), None)
        sc_ask = books[sc_side].best_ask if sc_side else None
        out.append(card("scalper", "Early Scalper", config.ENABLE_SCALPER,
                        left >= config.ES_MIN_LEFT_S,
                        f"only with {config.ES_MIN_LEFT_S // 60} min or more left",
                        [(f"{config.ES_MIN_LEFT_S // 60}+ minutes left", left >= config.ES_MIN_LEFT_S, f"{left / 60:.0f}m"),
                         (f"A side at {config.ES_MIN_PRICE * 100:.0f}-{config.ES_MAX_PRICE * 100:.0f}¢", sc_side is not None,
                          f"{sc_ask * 100:.0f}¢" if sc_ask is not None else "–"),
                         ("Tight spread, enough contracts", self.rules.book_ok(books[sc_side])[0] if sc_side else False,
                          "ok" if sc_side and self.rules.book_ok(books[sc_side])[0] else "–")], sd=sc_side))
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
                             ("BTC moving its way" if not config.MOM_MAX_AGAINST_Z else
                              f"BTC not moving against it (≥ -{config.MOM_MAX_AGAINST_Z:g}σ)",
                              tz is None or tz >= -config.MOM_MAX_AGAINST_Z, "–" if tz is None else f"{tz:+.1f}σ"),
                             ("Not a spike", tz is None or tz <= config.MOM_SPIKE_Z, ""),
                             ("Not overextended (TA)", not (side and ta.overextended(side, snap)), ta.label(snap)),
                             ("Tight spread, enough contracts", book_ok[0], "" if book_ok[0] else book_ok[1])],
                            hold=config.MOM_CONFIRM_S))
            out.append(card("latefav", "Late Entry", config.ENABLE_LATE_FAV,
                            config.LATEFAV_END_S <= left <= config.LATEFAV_START_S,
                            (f"opens with {config.LATEFAV_START_S // 60}:{config.LATEFAV_START_S % 60:02d} left" if left > config.LATEFAV_START_S
                             else "done for this window"),
                            [(f"Price {config.LATEFAV_MIN_PRICE * 100:.0f}–{config.LATEFAV_MAX_PRICE * 100:.0f}¢",
                              ask is not None and config.LATEFAV_MIN_PRICE <= ask <= config.LATEFAV_MAX_PRICE,
                              f"{ask * 100:.0f}¢" if ask is not None else "–"),
                             (f"Bot very sure (≥ {strategies.phi(config.LATEFAV_Z):.0%})", ps >= strategies.phi(config.LATEFAV_Z), f"{ps:.0%}"),
                             ("Lead not shrinking fast", tz is None or tz >= -config.LATEFAV_MAX_AGAINST_Z,
                              "–" if tz is None else f"{tz:+.1f}σ"),
                             *([("Not overextended (TA)", not (side and ta.overextended(side, snap)), ta.label(snap))]
                               if config.TA_APPLY_LATEFAV else []),
                             ("Tight spread, enough contracts", book_ok[0], "" if book_ok[0] else book_ok[1])]))
            mf_side = next((s for s in ("up", "down") if books[s].best_ask is not None and
                            config.MIDFAV_MIN_PRICE - 1e-9 <= books[s].best_ask <= config.MIDFAV_MAX_PRICE + 1e-9), None)
            mf_show = mf_side or side
            mf_ask = books[mf_show].best_ask if mf_show else None
            st, en = config.MIDFAV_START_S, config.MIDFAV_END_S
            out.append(card("midfav", "Mid Entry", config.ENABLE_MIDFAV, en <= left <= st,
                            (f"opens with {st // 60}:{st % 60:02d} left" if left > st else "done for this window"),
                            [(f"Under {st // 60}:{st % 60:02d} left", en <= left <= st, f"{max(0, left):.0f}s"),
                             (f"Price {config.MIDFAV_MIN_PRICE * 100:.0f}–{config.MIDFAV_MAX_PRICE * 100:.0f}¢",
                              mf_side is not None, f"{mf_ask * 100:.0f}¢" if mf_ask is not None else "–"),
                             *(self.midfav_confidence(now, mf_show, books) if config.MIDFAV_CONFIDENCE and mf_show else [])],
                            hold=config.MIDFAV_CONFIRM_S, sd=mf_show))
            if config.ENABLE_FORCED:
                fa = books[side].best_ask if side else None
                bought = (pos.shares["up"] or pos.shares["down"] or
                          any(self.setup_entries.get(s) for s in ("momentum", "latefav", "midfav")))
                out.append(card("forced", "Late Backup", True,
                                config.LATEFAV_END_S <= left <= config.FORCE_AT_LEFT_S and not bought,
                                (f"only in the last {config.FORCE_AT_LEFT_S // 60}:{config.FORCE_AT_LEFT_S % 60:02d}" if left > config.FORCE_AT_LEFT_S
                                 else "a setup already bought" if bought else "done for this window"),
                                [("Nothing bought yet this window", not bought, "bought" if bought else "clear"),
                                 (f"Favorite {config.FORCE_MIN_PRICE * 100:.0f}-{config.FORCE_MAX_PRICE * 100:.0f}¢ ({side.upper()})",
                                  fa is not None and config.FORCE_MIN_PRICE <= fa <= config.FORCE_MAX_PRICE,
                                  f"{fa * 100:.0f}¢" if fa is not None else "–")]))
        self.setups = out
        return out

    def _mid_ago(self, now, back, tol=15.0):
        """Up mid as of `back` seconds ago: the last reading at or before then, if no older than `tol`
        seconds before it. None if the bot wasn't watching then."""
        best = None
        for t, m in self.mid_hist:
            if now - back - tol <= t <= now - back:
                best = m
        return best

    def midfav_confidence(self, now, side, books):
        """Mid Entry's confidence checks: [(label, ok, value)]."""
        b, a = books[side].best_bid, books[side].best_ask
        old = self._mid_ago(now, 60)
        rise = None
        if b is not None and a is not None and old is not None:
            rise = (b + a) / 2 - (old if side == "up" else 1 - old)
        sig = self.sampler.sigma_minutes(now)
        bp = sig * 1e4 if sig is not None else None
        return [(f"Price rose into range (≥ +{config.MIDFAV_RISE_MIN * 100:g}¢ in 1 min)",
                 rise is not None and rise >= config.MIDFAV_RISE_MIN - 1e-9,
                 "–" if rise is None else f"{rise * 100:+.1f}¢"),
                (f"BTC calm (≤ {config.MIDFAV_MAX_VOL_BP:g} bp/s, 1-min moves)",
                 bp is not None and bp <= config.MIDFAV_MAX_VOL_BP, "–" if bp is None else f"{bp:.2f}")]

    def _idle_note(self, elapsed, left):
        notes = []
        if elapsed < config.EARLIEST_ENTRY_MIN * 60:
            return f"no new buys before minute {config.EARLIEST_ENTRY_MIN}"
        if config.ENABLE_MOMENTUM:
            if elapsed < config.MOM_START_MIN * 60:
                notes.append(f"momentum opens at minute {config.MOM_START_MIN}")
            elif elapsed <= config.MOM_END_MIN * 60:
                notes.append("momentum: watching")
        if config.ENABLE_LATE_FAV:
            if left > config.LATEFAV_START_S:
                notes.append(f"late favorite opens with {config.LATEFAV_START_S // 60}:{config.LATEFAV_START_S % 60:02d} left")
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
                    oid = await self.ex.place_bid(self.mkt, side, q.price, size, now=now)
                    if oid is not None:
                        self.quotes[side] = (oid, q.price, now)
