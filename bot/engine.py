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
import math
import os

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
        if not gate_ok:
            self.entry_note = why
            if cands:
                self.rules.note_block(why, now)
            await self.pull_quotes()
            return
        self.entry_note = self._idle_note(elapsed, left)

        for o in cands:
            key = (o.strategy, o.side)
            if now < self.cooldown.get(key, 0):
                continue
            if self.setup_entries.get(o.strategy, 0) >= config.MAX_ENTRIES_PER_SETUP:
                continue                                     # this setup already fired this window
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
                shares = math.floor(usd / max(o.limit + self.mkt.fees.per_share(o.limit), 0.01))
                if shares < self.mkt.min_size:
                    if not self.ex.live and self.ex.balance < o.limit + self.mkt.fees.per_share(o.limit):
                        self.risk.halt("Out of paper money. Press RESET PAPER in Settings to start over.")
                        return
                    self.rules.note_block(f"{o.strategy}: budget too small for one contract", now)
                    continue
                o.shares = shares
                # 5. send
                self.last_signal = f"{o.strategy}: {o.reason}"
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
            await self.pull_quotes()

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
                else:
                    c.update(state="go", detail=f"buy {side.upper()} up to {min(ask + config.MAX_SLIPPAGE, 0.99) * 100:.0f}¢")
            if c["state"] != "go" and c["state"] != "confirming":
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
