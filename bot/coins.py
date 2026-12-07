"""Other coins: the hourly-favorite setup on ETH / SOL / XRP 'above $X' ladders (KXETHD, KXSOLD,
KXXRPD), each toggled and sized on its own.

It mirrors the BTC hourly favorite, minus the fair-value model: late in the hour it rests a bid on
the favorite nearest a per-coin price dial (the 'mid favorite' standard, 75¢ by default) and holds
it to settlement. Off to start and real money by default ({COIN}_PAPER off): once on, and with the bot Started in live/demo it places
real orders through the same KalshiExchange the 15-minute bot uses (post-only, short TTL, kill-switch
order group), one contract a trade.

These ladders are far thinner than BTC (see research/multicoin), so each coin is off by default and
meant to be proven on paper first.
"""
import asyncio
import json
import math
import os
import time
import types

import config
from bot.exchange import PaperExchange, position_from_dict, position_to_dict
from bot.kalshi import parse_market
from bot.vault import Vault
from bot.hourly import side_prices, _f, _label, _ts, _side_ask
from bot.openbets import bet_row, bid_row

COINS = [("ETH", "KXETHD"), ("SOL", "KXSOLD"), ("XRP", "KXXRPD")]


def pick(markets, seconds_left, target, tolerance, max_spread, start_min, end_s):
    """The favorite nearest the price dial, within tolerance and a tight spread, in the entry window.
    Returns (market dict, side, bid, ask) or None."""
    if not (end_s <= seconds_left <= start_min * 60):
        return None
    best, key = None, None
    for m in markets:
        sp = side_prices(m)
        if not sp:
            continue
        side, bid, ask = sp
        if abs(ask - target) > tolerance + 1e-9:
            continue
        if ask - bid > max_spread + 1e-9:
            continue
        k = (abs(ask - target), -(_f(m.get("volume_fp")) or 0))      # closest to the dial, then most volume
        if key is None or k < key:
            best, key = (m, side, bid, ask), k
    return best


class CoinFav:
    def __init__(self, coin, series, events=None):
        self.coin, self.series = coin, series
        self.mode_tag = self._tag()                       # strategy tag on real fills / settled rows
        self._events = events or (lambda *a, **k: None)
        self.bot = None                                   # the runner sets this: for real money via bot.ex
        self.ex = PaperExchange(self._quiet)
        self.ex.mode_name = lambda: f"{self.mode_tag}-paper"
        self.ex.vault = Vault(f"{self.mode_tag}-paper")
        self.ex.balance = self._paper_balance()
        self.state_file = os.path.join(config.HISTORY_DIR, f"coin_{self.mode_tag}_paper.json")
        self.markets, self.closes, self.entered = {}, {}, set()
        self.pending = None                               # paper resting bid
        self.real = None                                  # real resting bid
        self.real_hold = {}                               # ticker -> (Market, side, event)
        self.tp = {}                                      # ticker -> resting 99¢ take-profit bid (paper)
        self.real_tp = {}                                 # ticker -> resting 99¢ take-profit bid (real)
        self.since, self.seen = {}, set()
        self._ms, self._labels = [], {}                   # latest market rows; ticker -> 'above $3,101' for the CURRENT BET card
        self.view = {"status": "starting", "hour": None, "left": None, "pick": None, "checks": []}
        self.last_warn = 0.0
        self._open_events, self._events_at, self._event_close = [], 0.0, {}
        self._load()

    # ---- config (read live) ----
    def enabled(self):
        return bool(getattr(config, f"ENABLE_{self.coin}", False))

    def paper(self):
        return bool(getattr(config, f"{self.coin}_PAPER", False))

    def target(self):
        return max(0.5, min(0.99, getattr(config, f"{self.coin}_ENTRY_CENTS", 75) / 100.0))

    def _tag(self):
        return self.coin.lower()

    def _name(self):
        return f"{self.coin} 1hr"

    def _paper_balance(self):
        return config.MULTICOIN_PAPER_BALANCE

    # ---- per-setup knobs (the 15-minute coins override these; see bot/coins15.py) ----
    def _pick(self, ms, left):
        return pick(ms, left, self.target(), config.MULTICOIN_TOLERANCE, config.MULTICOIN_MAX_SPREAD,
                    config.MULTICOIN_START_MIN, config.MULTICOIN_END_S)

    def _min_px(self):
        return self.target() - config.MULTICOIN_TOLERANCE

    def _max_px(self):
        return self.target() + config.MULTICOIN_TOLERANCE

    def _contracts(self):
        return 1 if config.ONE_CONTRACT_ONLY else max(1, int(config.MULTICOIN_CONTRACTS))

    def _confirm_s(self):
        return config.MULTICOIN_CONFIRM_S

    def _wait_s(self):
        return config.MULTICOIN_WAIT_S

    def _end_s(self):
        return config.MULTICOIN_END_S

    def _poll_s(self):
        return config.MULTICOIN_POLL_S

    def _real_ex(self):
        ex = getattr(self.bot, "ex", None) if self.bot is not None else None
        if ex is not None and getattr(ex, "live", False) and not self.paper():
            return ex
        return None

    # ---- plumbing ----
    def _quiet(self, kind, text, **data):
        if kind == "fill":
            self.event("fill", text)

    def event(self, kind, text, real=False):
        self._events(kind, f"{self.coin} ({'real' if real else 'paper'}): {text}")

    def _save(self):
        st = {"balance": self.ex.balance, "entered": sorted(self.entered)[-50:],
              "positions": {tk: {"pos": position_to_dict(p), "close": self.closes.get(tk)}
                            for tk, p in self.ex.positions.items()
                            if p.shares["up"] > 0 or p.shares["down"] > 0}}
        try:
            os.makedirs(os.path.dirname(self.state_file), exist_ok=True)
            tmp = self.state_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump(st, f)
            os.replace(tmp, self.state_file)
        except OSError:
            pass

    def _load(self):
        import csv
        try:
            with open(config.TRADE_LOG, newline="") as f:
                for r in csv.DictReader(f):
                    if r.get("mode") == f"{self.mode_tag}-paper":
                        self.ex.settled.append({k: (float(v) if k in ("up", "down", "cost", "fees", "pnl", "balance")
                                                    else v) for k, v in r.items()})
        except (OSError, ValueError):
            pass
        try:
            with open(self.state_file) as f:
                st = json.load(f)
        except (OSError, ValueError):
            return
        self.ex.balance = float(st.get("balance", self.ex.balance))
        self.entered = set(st.get("entered", []))
        for tk, d in (st.get("positions") or {}).items():
            self.ex.positions[tk] = position_from_dict(d["pos"])
            self.closes[tk] = d.get("close") or 0
            self.markets[tk] = types.SimpleNamespace(ticker=tk, close=self.closes[tk])

    # ---- loop ----
    async def run(self, client, fees):
        await asyncio.sleep(1.0 + hash(self.coin) % 3)    # stagger coins so their polls don't bunch up
        while True:
            try:
                await self.step(client, fees, time.time())
            except Exception as e:
                if time.time() - self.last_warn > 300:
                    self.last_warn = time.time()
                    self.event("warn", f"skipped a check ({e})")
            await asyncio.sleep(self._poll_s())

    async def step(self, client, fees, now):
        real_ex = self._real_ex()
        if real_ex is not None:
            await self._settle_real(real_ex, client, now)
            if not self.enabled():
                await self._cancel_real(real_ex, "turned off")
                self.view.update(status="off", pick=None, checks=[])
                return
            await self._step_core(client, fees, now, real_ex, bool(getattr(self.bot, "trading", False)))
            return
        if self.real:
            self.real = None                              # the bot's cancel-all clears a stray real bid
        await self._settle_due(self.ex, client, now)
        if not self.enabled():
            await self._cancel_pending(self.ex, "turned off")
            self.view.update(status="off", pick=None, checks=[])
            return
        await self._step_core(client, fees, now, None, True)

    async def _current_event(self, client, now):
        if now - self._events_at > 60:
            d = await client._req("GET", "/events", params={"series_ticker": self.series,
                                                            "status": "open", "limit": 100})
            self._open_events = [e["event_ticker"] for e in d.get("events", [])]
            self._events_at = now
            self._event_close = {k: v for k, v in self._event_close.items() if k in self._open_events}
        best = (None, None)
        for ev in self._open_events:
            if ev not in self._event_close:
                ms = (await client._req("GET", "/markets", params={"event_ticker": ev, "limit": 1})).get("markets", [])
                if not ms:
                    continue
                self._event_close[ev] = _ts(ms[0]["close_time"])
            c = self._event_close[ev]
            if now < c <= now + 3600 + 30 and (best[1] is None or c < best[1]):
                best = (ev, c)
        return best

    async def _step_core(self, client, fees, now, live, can_place):
        event, close = await self._current_event(client, now)
        if not event:
            self.view.update(status="no hourly market open this hour", pick=None, checks=[], hour=None)
            return
        ms = (await client._req("GET", "/markets", params={"event_ticker": event, "limit": 500})).get("markets", [])
        ms = [m for m in ms if m.get("status") in ("active", "open")]
        if not ms:
            return
        left = close - now
        self._ms = ms
        if live is not None and self.real:
            await self._manage_real(live, ms, now, can_place)
        elif live is None and self.pending:
            await self._manage_pending(self.ex, client, ms, now)
        p = self._pick(ms, left)
        self._show(event, left, p, now)
        if live is not None:
            await self._manage_tp_real(live, now)
        else:
            await self._manage_tp_paper(self.ex, ms, now)
        resting = self.real if live is not None else self.pending
        if not can_place or event in self.entered or resting or not p:
            if not p:
                self.since.clear()
            return
        m, side, bid, ask = p
        key = (m["ticker"], side)
        self.since = {key: self.since.get(key, now)}
        if now - self.since[key] < self._confirm_s():
            return
        if live is not None:
            await self._place_real(client, live, fees, m, side, now)
        else:
            await self._place(self.ex, client, fees, m, side, now)

    # ---- orders: paper ----
    async def _place(self, ex, client, fees, m, side, now):
        mk = parse_market(m, fees)
        books = await client.books(mk.ticker)
        b = books[side]
        if b.best_ask is None:
            return
        bid = b.best_bid or (b.best_ask - mk.tick_at(b.best_ask))
        px = bid + mk.tick_at(bid) if bid + mk.tick_at(bid) < b.best_ask - 1e-9 else bid
        px = mk.floor_price(min(px, self._max_px()))
        if not (self._min_px() - 0.02 <= px < b.best_ask):
            return
        n = self._contracts()
        if n * px > ex.balance:
            self.view["status"] = "out of paper money"
            return
        self.markets[mk.ticker], self.closes[mk.ticker] = mk, mk.close
        self._labels[mk.ticker] = _label(m)
        ex.fill_reason = f"{self.coin} favorite"
        oid = await ex.place_bid(mk, side, px, n, strategy=self.mode_tag, reason=f"{self.coin} favorite", now=now)
        if oid is None:
            return
        self.pending = {"oid": oid, "ticker": mk.ticker, "side": side, "price": px, "placed": now,
                        "event": m["event_ticker"], "base": ex.pos(mk).shares[side]}
        self.event("signal", f"bid {n} {'Yes' if side == 'up' else 'No'} on {_label(m)} at {px * 100:.0f}¢ "
                             f"({(mk.close - now) / 60:.0f} min left)")

    async def _manage_pending(self, ex, client, ms, now):
        pe = self.pending
        try:
            trades = await client.trades_since(pe["ticker"], pe["placed"] - 2)
        except Exception:
            trades = []
        for t in reversed(trades):
            if t.get("trade_id") in self.seen:
                continue
            self.seen.add(t.get("trade_id"))
            ex.on_trade(t)
        m = next((x for x in ms if x["ticker"] == pe["ticker"]), None)
        a = self._ask_of(m, pe["side"]) if m else None
        if a is not None and a <= pe["price"] + 1e-9:
            ex.cross_fill(pe["oid"], types.SimpleNamespace(best_ask=a, ask_levels=lambda: [(a, 1e9)]))
        mk = self.markets[pe["ticker"]]
        if ex.pos(mk).shares[pe["side"]] - pe["base"] >= 1:
            self.entered.add(pe["event"])
        gone = pe["oid"] not in ex.orders
        in_band = a is not None and self._min_px() - 0.02 <= a <= self._max_px() + 0.02
        if gone or not in_band or now - pe["placed"] >= self._wait_s() or mk.close - now < self._end_s():
            why = "filled" if gone else "price left the range" if not in_band else "not filled in time"
            await self._cancel_pending(ex, why)
        self._save()

    async def _cancel_pending(self, ex, why):
        pe, self.pending = self.pending, None
        if not pe:
            return
        if pe["oid"] in ex.orders:
            await ex.cancel(pe["oid"])
        if why != "filled":
            self.event("info", f"bid at {pe['price'] * 100:.0f}¢ canceled ({why})")

    # ---- 99¢ take-profit on a held position ----
    def _ask_of(self, m, side):
        """The ask of `side` when it is the favorite (the favorite setups only hold the favorite), else None."""
        sp = side_prices(m)
        return sp[2] if sp and sp[0] == side else None

    def _tp_enabled(self):
        return config.TP_PRICE > 0

    def _tp_other_px(self, pos, side):
        """Price of the resting bid on the OTHER side that closes this lot (its side worth TP_PRICE)."""
        return round(1 - config.TP_PRICE, 4)

    def _tp_label(self):
        return f"{int(config.TP_PRICE * 100)}¢ take-profit"

    async def _manage_tp_paper(self, ex, ms, now):
        if not self._tp_enabled():
            return
        for tk, pos in list(ex.positions.items()):
            up, dn = pos.shares["up"], pos.shares["down"]
            side = "up" if up - dn > 1e-9 else "down" if dn - up > 1e-9 else None
            cur = self.tp.get(tk)
            if side is None:
                if cur and cur["oid"] in ex.orders:
                    await ex.cancel(cur["oid"])
                self.tp.pop(tk, None)
                continue
            other = "down" if side == "up" else "up"
            mk = self.markets.get(tk)
            if not mk or mk.close - now < 1:
                continue
            m = next((x for x in ms if x["ticker"] == tk), None)
            if cur and cur["oid"] in ex.orders and m:
                oa = _side_ask(m, other)
                if oa is not None:
                    ex.cross_fill(cur["oid"], types.SimpleNamespace(best_ask=oa, ask_levels=lambda oa=oa: [(oa, 1e9)]))
            if cur and cur["oid"] not in ex.orders:
                self.tp.pop(tk, None)
                cur = None
            if not cur:
                p = mk.floor_price(self._tp_other_px(pos, side))
                if p >= 0.001:
                    ex.fill_reason = self._tp_label()
                    oid = await ex.place_bid(mk, other, p, int(abs(up - dn) + 1e-9),
                                             strategy=f"exit-take-profit:{self.mode_tag}", reason="take-profit", now=now)
                    self.tp[tk] = {"oid": oid, "price": p}
            self._save()

    async def _manage_tp_real(self, live, now):
        if not self._tp_enabled():
            return
        for tk, (mk, side, event) in list(self.real_hold.items()):
            if now >= getattr(mk, "close", 0):
                continue
            other = "down" if side == "up" else "up"
            pos = live.pos(mk)
            open_n = int(pos.shares[side] - pos.shares[other] + 1e-9)
            cur = self.real_tp.get(tk)
            if cur and cur["oid"] not in live.orders:
                self.real_tp.pop(tk, None)
                cur = None
            if open_n < 1:
                if cur:
                    try:
                        await live.cancel(cur["oid"])
                    except Exception:
                        pass
                    self.real_tp.pop(tk, None)
                continue
            if not cur:
                p = mk.floor_price(self._tp_other_px(pos, side))
                if p >= 0.001:
                    oid = await live.place_bid(mk, other, p, open_n, strategy=f"exit-take-profit:{self.mode_tag}",
                                               reason="take-profit", ttl=max(60, int(mk.close - now)), now=now)
                    if oid is not None:
                        self.real_tp[tk] = {"oid": oid, "price": p}

    async def _settle_due(self, ex, client, now):
        for tk, p in list(ex.positions.items()):
            if p.shares["up"] <= 0 and p.shares["down"] <= 0:
                continue
            if now < self.closes.get(tk, 0) + 5:
                continue
            winner, _ = await client.result(tk)
            if not winner:
                continue
            mk = self.markets.get(tk) or types.SimpleNamespace(ticker=tk, close=self.closes.get(tk, 0))
            pnl = await ex.settle(mk, winner)
            if pnl is not None:
                self.event("settle", f"{tk} settled {'Yes' if winner == 'up' else 'No'}: "
                                     f"{'+' if pnl >= 0 else '-'}${abs(pnl):.2f}")
            self._save()

    # ---- orders: real (shared live exchange) ----
    async def _place_real(self, client, live, fees, m, side, now):
        mk = parse_market(m, fees)
        books = await client.books(mk.ticker)
        b = books[side]
        if b.best_ask is None:
            return
        bid = b.best_bid or (b.best_ask - mk.tick_at(b.best_ask))
        px = bid + mk.tick_at(bid) if bid + mk.tick_at(bid) < b.best_ask - 1e-9 else bid
        px = mk.floor_price(min(px, self._max_px()))
        if not (self._min_px() - 0.02 <= px < b.best_ask):
            return
        n = self._contracts()
        self.markets[mk.ticker], self.closes[mk.ticker] = mk, mk.close
        self._labels[mk.ticker] = _label(m)
        base = live.pos(mk).shares[side]
        oid = await live.place_bid(mk, side, px, n, strategy=self.mode_tag, reason=f"{self.coin} favorite",
                                   ttl=self._wait_s(), now=now)
        if oid is None:
            return
        self.real = {"oid": oid, "ticker": mk.ticker, "side": side, "price": px, "placed": now,
                     "event": m["event_ticker"], "base": base, "n": n}
        self.event("signal", f"bid {n} {'Yes' if side == 'up' else 'No'} on {_label(m)} at {px * 100:.0f}¢ "
                             f"({(mk.close - now) / 60:.0f} min left)", real=True)

    async def _manage_real(self, live, ms, now, can_place):
        pe = self.real
        mk = self.markets.get(pe["ticker"])
        got = (live.pos(mk).shares[pe["side"]] - pe["base"]) if mk else 0
        if got >= 1 and mk:
            self.entered.add(pe["event"])
            self.real_hold[pe["ticker"]] = (mk, pe["side"], pe["event"])
        m = next((x for x in ms if x["ticker"] == pe["ticker"]), None)
        a = self._ask_of(m, pe["side"]) if m else None
        gone = pe["oid"] not in live.orders
        in_band = a is not None and self._min_px() - 0.02 <= a <= self._max_px() + 0.02
        if got >= pe["n"] or gone or not in_band or not can_place or now - pe["placed"] >= self._wait_s() \
                or (mk and mk.close - now < self._end_s()):
            why = "filled" if got >= 1 else "price left the range" if not in_band else \
                  "trading stopped" if not can_place else "not filled in time"
            await self._cancel_real(live, why)

    async def _cancel_real(self, live, why):
        pe, self.real = self.real, None
        if not pe:
            return
        if live is not None and pe["oid"] in live.orders:
            try:
                await live.cancel(pe["oid"])
            except Exception:
                pass
        if why != "filled":
            self.event("info", f"bid at {pe['price'] * 100:.0f}¢ canceled ({why})", real=True)

    async def _settle_real(self, live, client, now):
        for tk, (mk, side, event) in list(self.real_hold.items()):
            if now < self.closes.get(tk, getattr(mk, "close", 0)) + 5:
                continue
            try:
                winner, official = await client.result(tk)
            except Exception:
                winner = None
            if not winner:
                continue
            try:
                pnl = await live.settle(mk, winner, official)
            except Exception as e:
                self.event("warn", f"couldn't settle {tk} ({e}); will retry", real=True)
                continue
            if pnl is not None:
                self.event("settle", f"{tk} settled {'Yes' if winner == 'up' else 'No'}: "
                                     f"{'+' if pnl >= 0 else '-'}${abs(pnl):.2f}", real=True)
            self.real_hold.pop(tk, None)

    # ---- what's open right now (the CURRENT BET card) ----
    def open_bets(self):
        live = self._real_ex()
        real = live is not None
        rows = []
        if real:
            held = [(tk, live.positions.get(tk)) for tk in self.real_hold]
            resting = self.real
        else:
            held = list(self.ex.positions.items())
            resting = self.pending
        for tk, pos in held:
            if pos is None:
                continue
            m = next((x for x in self._ms if x["ticker"] == tk), None)
            r = bet_row(self._name(), real, tk, pos, self._labels.get(tk, ""), m, self.closes.get(tk))
            if r:
                rows.append(r)
        if resting:
            rows.append(bid_row(self._name(), real, resting["ticker"], resting["side"], resting["price"], 1,
                                self._labels.get(resting["ticker"], ""), self.closes.get(resting["ticker"])))
        return rows

    # ---- dashboard ----
    def _show(self, event, left, p, now):
        m = p[0] if p else None
        tgt = self.target()
        checks = [{"label": f"Last {config.MULTICOIN_START_MIN} min of the hour (not the final {config.MULTICOIN_END_S}s)",
                   "ok": config.MULTICOIN_END_S <= left <= config.MULTICOIN_START_MIN * 60, "val": f"{left / 60:.0f} min left"},
                  {"label": f"A favorite near {tgt * 100:.0f}¢ with a tight spread",
                   "ok": bool(p), "val": f"{_label(m)} {('Yes' if p[1] == 'up' else 'No')} {p[3] * 100:.0f}¢" if p else "–"},
                  {"label": "One trade per hour", "ok": event not in self.entered, "val": ""}]
        if p:
            held = now - self.since.get((m["ticker"], p[1]), now)
            checks.append({"label": f"Holds for {config.MULTICOIN_CONFIRM_S}s", "ok": held >= config.MULTICOIN_CONFIRM_S,
                           "val": f"{min(held, config.MULTICOIN_CONFIRM_S):.0f}s"})
        resting = self.real or self.pending
        status = ("bid resting" if resting else "bought this hour" if event in self.entered
                  else "watching" if p else "waiting for the last minutes" if left > config.MULTICOIN_START_MIN * 60
                  else "no favorite in range")
        self.view = {"status": status, "hour": event, "left": round(left), "checks": checks,
                     "pick": {"strike": _label(m), "side": p[1], "ask": p[3]} if p else None}

    def state(self):
        real_ex = self._real_ex()
        base = {"coin": self.coin, "series": self.series, "enabled": self.enabled(), "real_setting": not self.paper(),
                "entry_cents": int(round(self.target() * 100)), **self.view}
        if real_ex is not None:
            rows = [r for r in real_ex.settled if f"{self.mode_tag}=" in (r.get("strategies") or "")]
            cost = sum(r["cost"] for r in rows)
            contracts = sum(max(r["up"], r["down"]) for r in rows)
            return {**base, "paper": False, "mode": real_ex.mode_name(), "balance": round(real_ex.balance, 2),
                    "start": None, "trades": len(rows), "wins": sum(1 for r in rows if r["pnl"] > 0),
                    "pnl": round(sum(r["pnl"] for r in rows), 2),
                    "avg_price": round(cost / contracts, 3) if contracts else None,
                    "open": len(self.real_hold), "recent": rows[-6:][::-1]}
        rows = list(self.ex.settled)
        cost = sum(r["cost"] for r in rows)
        contracts = sum(max(r["up"], r["down"]) for r in rows)
        return {**base, "paper": True, "balance": round(self.ex.balance, 2), "start": config.MULTICOIN_PAPER_BALANCE,
                "trades": len(rows), "wins": sum(1 for r in rows if r["pnl"] > 0),
                "pnl": round(sum(r["pnl"] for r in rows), 2),
                "avg_price": round(cost / contracts, 3) if contracts else None,
                "open": sum(1 for p in self.ex.positions.values() if p.shares["up"] > 0 or p.shares["down"] > 0),
                "recent": rows[-6:][::-1]}


class Coins:
    """Runs the ETH / SOL / XRP hourly-favorite bots together."""
    def __init__(self, events=None):
        self.bots = [CoinFav(c, s, events) for c, s in COINS]

    async def run(self, client, fees):
        await asyncio.gather(*(b.run(client, fees) for b in self.bots))

    def state(self):
        return [b.state() for b in self.bots]
