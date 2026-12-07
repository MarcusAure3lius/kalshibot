"""Hourly favorite: Kalshi's hourly BTC "above $X" ladder (KXBTCD).

Paper by default. With config.HOURLY_PAPER off AND the bot Started in a live/demo mode, it places
real orders through the same KalshiExchange the 15-minute bot uses (post-only bid, short TTL, in the
shared order group with the kill switch), one contract a trade. Otherwise it runs on its own paper money.

Why this setup (research/hourly_edge.py, Kalshi data Nov 27 - Dec 3 2026, 128 hours):
  * Each hour Kalshi lists ~188 strikes ("BTC above $X at the top of the hour?"). Like the
    15-minute market, each settles on the 60-second BRTI average before the close.
  * Favorites priced 80-99c in the last 20 minutes won more often than their price: about
    +2.6c a contract for a resting bid at the best bid, positive in both the older and newer
    half of the data. Coin-flip prices (50-60c) and the first half of the hour showed nothing.
  * The trade tape showed no "smart" trade size: big trades lost like small ones, and takers
    lost about the fee. The pros on Kalshi are paid market makers; what a home bot can copy
    from them is never paying the ask.
So: one favorite per hour, late, bought with a resting bid, held to settlement.

It trades its own paper money ($100 by default) next to whatever the 15-minute bot is doing,
in every mode. Nothing here can place a real order: it only uses a PaperExchange.
"""
import asyncio
import json
import math
import os
import time
import types

import config
from bot.model import norm_cdf
from bot.exchange import PaperExchange, position_from_dict, position_to_dict
from bot.kalshi import parse_market
from bot.vault import Vault

MODE_NAME = "hourly-paper"


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def side_prices(m):
    """(favorite side 'up'/'down', its bid, its ask) for a market from the /markets list. 'up' = Yes."""
    yb, ya = _f(m.get("yes_bid_dollars")), _f(m.get("yes_ask_dollars"))
    if yb is None or ya is None or yb <= 0 or ya >= 1:
        return None
    if (yb + ya) / 2 >= 0.5:
        return "up", yb, ya
    return "down", round(1 - ya, 4), round(1 - yb, 4)


def _strike(m):
    for key in ("floor_strike", "cap_strike", "strike"):
        v = _f(m.get(key))
        if v:
            return v
    return None


def _side_ask(m, side):
    """The current ask for one side ('up'=Yes). Down ask = 1 - yes_bid."""
    yb, ya = _f(m.get("yes_bid_dollars")), _f(m.get("yes_ask_dollars"))
    if yb is None or ya is None:
        return None
    return ya if side == "up" else round(1 - yb, 4)


def fair_prob_above(spot, strike, seconds_left, sigma_per_s):
    """Lognormal, no drift: P(BTC at close > strike), from your own spot + volatility. This is the
    bot's independent fair value, the same idea the pros trade against the market price."""
    if not spot or not strike or not sigma_per_s or seconds_left <= 0:
        return None
    import math
    sd = sigma_per_s * math.sqrt(seconds_left)
    if sd <= 1e-9:
        return 1.0 if spot >= strike else 0.0
    return min(max(norm_cdf(math.log(spot / strike) / sd), 0.002), 0.998)


def pick(markets, seconds_left, spot=None, sigma=None):
    """The strike to buy now, or None. With the fair-value model on (and spot+vol available), bid the
    favorite the market underprices most (model prob of the side minus its ask), within the band and a
    tight spread. With the model off, fall back to the favorite nearest the target price.
    Returns (market dict, side, bid, ask)."""
    if not (config.HOURLY_END_S <= seconds_left <= config.HOURLY_START_MIN * 60):
        return None
    use_model = config.HOURLY_USE_MODEL and spot and sigma
    best, key = None, None
    for m in markets:
        sp = side_prices(m)
        if not sp:
            continue
        side, bid, ask = sp
        if not (config.HOURLY_MIN_PRICE - 1e-9 <= ask <= config.HOURLY_MAX_PRICE + 1e-9):
            continue
        if ask - bid > config.HOURLY_MAX_SPREAD + 1e-9:
            continue
        if use_model:
            p_up = fair_prob_above(spot, _strike(m), seconds_left, sigma)
            if p_up is None:
                continue
            p_side = p_up if side == "up" else 1 - p_up
            edge = p_side - ask                               # how underpriced the favorite is
            if edge < config.HOURLY_MIN_EDGE - 1e-9:
                continue
            k = (-round(edge, 4), -(_f(m.get("volume_fp")) or 0))   # biggest edge first, then most volume
        else:
            k = (abs(ask - config.HOURLY_TARGET_PRICE), -(_f(m.get("volume_fp")) or 0))
        if key is None or k < key:
            best, key = (m, side, bid, ask), k
    return best


class HourlyPaper:
    def __init__(self, events=None):
        self.sampler = None                               # the runner sets this: BTC spot + volatility
        self.bot = None                                   # the runner sets this: for real-money mode (bot.ex, bot.trading)
        self.real = None                                  # resting REAL order: dict(oid, ticker, side, price, placed, event, base, n)
        self.real_hold = {}                               # ticker -> (Market, side, event) for real positions awaiting settlement
        self.tp = {}                                      # ticker -> resting 99¢ take-profit bid (paper)
        self.real_tp = {}                                 # ticker -> resting 99¢ take-profit bid (real)
        self._events = events or (lambda *a, **k: None)
        self.ex = PaperExchange(self._quiet)
        self.ex.mode_name = lambda: MODE_NAME
        self.ex.vault = Vault(MODE_NAME)
        self.ex.balance = config.HOURLY_PAPER_BALANCE
        self.markets = {}            # ticker -> Market, for everything we hold or bid on
        self.closes = {}             # ticker -> close time
        self.entered = set()         # event tickers already traded (one trade per hour)
        self.pending = None          # resting paper bid: dict(oid, ticker, side, price, placed, limit)
        self.since = {}              # (ticker, side) -> first time it qualified (confirmation)
        self.seen = set()            # trade ids already fed to the paper exchange
        self.view = {"status": "starting", "hour": None, "left": None, "pick": None, "checks": []}
        self.last_warn = 0.0
        self._open_events, self._events_at, self._event_close = [], 0.0, {}
        self._load()

    # ---------- plumbing ----------
    def _quiet(self, kind, text, **data):
        if kind == "fill":
            self.event("fill", text)

    def event(self, kind, text, real=False):
        self._events(kind, f"Hourly ({'real' if real else 'paper'}): {text}")

    def _real_ex(self):
        """The live Kalshi exchange to trade real money through, or None. Real only when the toggle is
        off and the bot itself is running in a live/demo mode (reuses the 15-minute bot's exchange)."""
        bot = self.bot
        ex = getattr(bot, "ex", None) if bot is not None else None
        if ex is not None and getattr(ex, "live", False) and not config.HOURLY_PAPER:
            return ex
        return None

    def _save(self):
        st = {"balance": self.ex.balance, "entered": sorted(self.entered)[-50:],
              "positions": {tk: {"pos": position_to_dict(p), "close": self.closes.get(tk)}
                            for tk, p in self.ex.positions.items()
                            if p.shares["up"] > 0 or p.shares["down"] > 0}}
        try:
            os.makedirs(os.path.dirname(config.HOURLY_STATE_FILE), exist_ok=True)
            tmp = config.HOURLY_STATE_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(st, f)
            os.replace(tmp, config.HOURLY_STATE_FILE)
        except OSError:
            pass

    def _load(self):
        import csv
        try:                                         # settled hourly paper trades: stats survive restarts
            with open(config.TRADE_LOG, newline="") as f:
                for r in csv.DictReader(f):
                    if r.get("mode") == MODE_NAME:
                        self.ex.settled.append({k: (float(v) if k in ("up", "down", "cost", "fees", "pnl", "balance")
                                                    else v) for k, v in r.items()})
        except (OSError, ValueError):
            pass
        try:
            with open(config.HOURLY_STATE_FILE) as f:
                st = json.load(f)
        except (OSError, ValueError):
            return
        self.ex.balance = float(st.get("balance", self.ex.balance))
        self.entered = set(st.get("entered", []))
        for tk, d in (st.get("positions") or {}).items():
            self.ex.positions[tk] = position_from_dict(d["pos"])
            self.closes[tk] = d.get("close") or 0
            self.markets[tk] = types.SimpleNamespace(ticker=tk, close=self.closes[tk])

    # ---------- loop ----------
    async def run(self, client, fees):
        while True:
            try:
                await self.step(client, fees, time.time())
            except Exception as e:
                if time.time() - self.last_warn > 300:
                    self.last_warn = time.time()
                    self.event("warn", f"skipped a check ({e})")
            await asyncio.sleep(config.HOURLY_POLL_S)

    async def step(self, client, fees, now):
        real_ex = self._real_ex()
        if real_ex is not None:                           # real-money mode: reuse the live exchange
            await self._settle_real(real_ex, client, now)
            if not config.ENABLE_HOURLY:
                await self._cancel_real(real_ex, "turned off")
                self.view.update(status="off", pick=None, checks=[])
                return
            await self._step_real(client, fees, now, real_ex, bool(getattr(self.bot, "trading", False)))
            return
        if self.real:                                     # left real mode with a bid out; the bot's own
            self.real = None                              # cancel-all clears it on Kalshi
        await self._settle_due(client, now)
        if not config.ENABLE_HOURLY:
            await self._cancel_pending("turned off")
            self.view.update(status="off", pick=None, checks=[])
            return
        event, close = await self._current_event(client, now)
        if not event:
            self.view.update(status="no hourly market open this hour", pick=None, checks=[], hour=None)
            return
        ms = (await client._req("GET", "/markets", params={"event_ticker": event, "limit": 200})).get("markets", [])
        ms = [m for m in ms if m.get("status") in ("active", "open")]
        if not ms:
            return
        left = close - now
        spot = sigma = None
        if self.sampler is not None:
            spot = self.sampler.samples[-1][1] if getattr(self.sampler, "samples", None) else None
            sigma = self.sampler.sigma()
        if self.pending:
            await self._manage_pending(client, ms, now)
        p = pick(ms, left, spot, sigma)
        self._show(event, left, ms, p, now, spot, sigma)
        await self._manage_tp_paper(self.ex, ms, now)
        if event in self.entered or self.pending or not p:
            if not p:
                self.since.clear()
            return
        m, side, bid, ask = p
        key = (m["ticker"], side)
        self.since = {key: self.since.get(key, now)}
        if now - self.since[key] < config.HOURLY_CONFIRM_S:
            return
        await self._place(client, fees, m, side, now)

    async def _current_event(self, client, now):
        """(event ticker, close) for the open ladder that closes within the hour, or (None, None).
        Open events are re-listed every minute; each one's close time is read once."""
        if now - self._events_at > 60:
            d = await client._req("GET", "/events", params={"series_ticker": config.HOURLY_SERIES,
                                                            "status": "open", "limit": 100})
            self._open_events = [e["event_ticker"] for e in d.get("events", [])]
            self._events_at = now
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

    # ---------- orders ----------
    async def _place(self, client, fees, m, side, now):
        mk = parse_market(m, fees)
        books = await client.books(mk.ticker)
        b = books[side]
        if b.best_ask is None:
            return
        bid = b.best_bid or (b.best_ask - mk.tick_at(b.best_ask))
        px = bid + mk.tick_at(bid) if bid + mk.tick_at(bid) < b.best_ask - 1e-9 else bid
        px = mk.floor_price(min(px, config.HOURLY_MAX_PRICE))
        if not (config.HOURLY_MIN_PRICE - 0.02 <= px < b.best_ask):
            return
        n = max(1, int(config.HOURLY_CONTRACTS))
        if n * px > self.ex.balance:
            self.view["status"] = "out of paper money"
            return
        self.markets[mk.ticker], self.closes[mk.ticker] = mk, mk.close
        self.ex.fill_reason = "hourly favorite"
        oid = await self.ex.place_bid(mk, side, px, n, strategy="hourly", reason="hourly favorite", now=now)
        if oid is None:
            return
        self.pending = {"oid": oid, "ticker": mk.ticker, "side": side, "price": px, "placed": now,
                        "event": m["event_ticker"], "base": self.ex.pos(mk).shares[side]}
        self.event("signal", f"bid {n} {'Yes' if side == 'up' else 'No'} on {_label(m)} at {px * 100:.0f}¢ "
                             f"({(mk.close - now) / 60:.0f} min left)")

    async def _manage_pending(self, client, ms, now):
        pe = self.pending
        try:
            trades = await client.trades_since(pe["ticker"], pe["placed"] - 2)
        except Exception:
            trades = []
        for t in reversed(trades):
            if t.get("trade_id") in self.seen:
                continue
            self.seen.add(t.get("trade_id"))
            self.ex.on_trade(t)
        m = next((x for x in ms if x["ticker"] == pe["ticker"]), None)
        sp = side_prices(m) if m else None
        if m and sp and sp[0] == pe["side"] and sp[2] <= pe["price"] + 1e-9:
            self.ex.cross_fill(pe["oid"], types.SimpleNamespace(best_ask=sp[2], ask_levels=lambda: [(sp[2], 1e9)]))
        mk = self.markets[pe["ticker"]]
        got = self.ex.pos(mk).shares[pe["side"]] - pe["base"]
        if got >= 1:
            self.entered.add(pe["event"])
        gone = pe["oid"] not in self.ex.orders
        in_band = sp and sp[0] == pe["side"] and config.HOURLY_MIN_PRICE - 0.02 <= sp[2] <= config.HOURLY_MAX_PRICE + 0.02
        if gone or not in_band or now - pe["placed"] >= config.HOURLY_WAIT_S or mk.close - now < config.HOURLY_END_S:
            why = "filled" if gone else "price left the range" if not in_band else "not filled in time"
            await self._cancel_pending(why)
        self._save()

    async def _cancel_pending(self, why):
        pe, self.pending = self.pending, None
        if not pe:
            return
        if pe["oid"] in self.ex.orders:
            await self.ex.cancel(pe["oid"])
        if why != "filled":
            self.event("info", f"bid at {pe['price'] * 100:.0f}¢ canceled ({why})")

    # ---------- 99¢ take-profit on a held position ----------
    async def _manage_tp_paper(self, ex, ms, now):
        """Rest a 1¢ bid on the other side of any held paper position; when its side reaches TP_PRICE
        the bid fills, pairing the position so it settles to the locked profit."""
        if config.TP_PRICE <= 0:
            return
        pxw = round(1 - config.TP_PRICE, 4)
        for tk, pos in list(ex.positions.items()):
            up, dn = pos.shares["up"], pos.shares["down"]
            side = "up" if up - dn > 1e-9 else "down" if dn - up > 1e-9 else None
            cur = self.tp.get(tk)
            if side is None:                                           # already paired/flat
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
                p = mk.floor_price(pxw)
                if p >= 0.001:
                    ex.fill_reason = f"{int(config.TP_PRICE * 100)}¢ take-profit"
                    oid = await ex.place_bid(mk, other, p, int(abs(up - dn) + 1e-9),
                                             strategy="exit-take-profit:hourly", reason="take-profit", now=now)
                    self.tp[tk] = {"oid": oid, "price": p}
            self._save()

    async def _manage_tp_real(self, live, now):
        if config.TP_PRICE <= 0:
            return
        pxw = round(1 - config.TP_PRICE, 4)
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
            if open_n < 1:                                            # filled (paired) or gone
                if cur:
                    try:
                        await live.cancel(cur["oid"])
                    except Exception:
                        pass
                    self.real_tp.pop(tk, None)
                continue
            if not cur:
                p = mk.floor_price(pxw)
                if p >= 0.001:
                    oid = await live.place_bid(mk, other, p, open_n, strategy="exit-take-profit:hourly",
                                               reason="take-profit", ttl=max(60, int(mk.close - now)), now=now)
                    if oid is not None:
                        self.real_tp[tk] = {"oid": oid, "price": p}

    # ---------- settlement ----------
    async def _settle_due(self, client, now):
        for tk, p in list(self.ex.positions.items()):
            if p.shares["up"] <= 0 and p.shares["down"] <= 0:
                continue
            if now < self.closes.get(tk, 0) + 5:
                continue
            winner, _ = await client.result(tk)
            if not winner:
                continue
            mk = self.markets.get(tk) or types.SimpleNamespace(ticker=tk, close=self.closes.get(tk, 0))
            pnl = await self.ex.settle(mk, winner)
            if pnl is not None:
                self.event("settle", f"{tk} settled {'Yes' if winner == 'up' else 'No'}: "
                                     f"{'+' if pnl >= 0 else '-'}${abs(pnl):.2f}")
            self._save()

    # ---------- real money (reuses the live KalshiExchange) ----------
    async def _step_real(self, client, fees, now, live, can_place):
        event, close = await self._current_event(client, now)
        if not event:
            self.view.update(status="no hourly market open this hour", pick=None, checks=[], hour=None)
            return
        ms = (await client._req("GET", "/markets", params={"event_ticker": event, "limit": 200})).get("markets", [])
        ms = [m for m in ms if m.get("status") in ("active", "open")]
        if not ms:
            return
        left = close - now
        spot = sigma = None
        if self.sampler is not None and getattr(self.sampler, "samples", None):
            spot, sigma = self.sampler.samples[-1][1], self.sampler.sigma()
        if self.real:
            await self._manage_real(live, ms, now, can_place)
        p = pick(ms, left, spot, sigma)
        self._show(event, left, ms, p, now, spot, sigma)
        await self._manage_tp_real(live, now)
        if not can_place or event in self.entered or self.real or not p:
            if not p:
                self.since.clear()
            return
        m, side, bid, ask = p
        key = (m["ticker"], side)
        self.since = {key: self.since.get(key, now)}
        if now - self.since[key] < config.HOURLY_CONFIRM_S:
            return
        await self._place_real(client, live, fees, m, side, now)

    async def _place_real(self, client, live, fees, m, side, now):
        mk = parse_market(m, fees)
        books = await client.books(mk.ticker)
        b = books[side]
        if b.best_ask is None:
            return
        bid = b.best_bid or (b.best_ask - mk.tick_at(b.best_ask))
        px = bid + mk.tick_at(bid) if bid + mk.tick_at(bid) < b.best_ask - 1e-9 else bid
        px = mk.floor_price(min(px, config.HOURLY_MAX_PRICE))
        if not (config.HOURLY_MIN_PRICE - 0.02 <= px < b.best_ask):
            return
        n = max(1, int(config.HOURLY_CONTRACTS))
        self.markets[mk.ticker], self.closes[mk.ticker] = mk, mk.close
        base = live.pos(mk).shares[side]
        oid = await live.place_bid(mk, side, px, n, strategy="hourly", reason="hourly favorite",
                                   ttl=config.HOURLY_WAIT_S, now=now)
        if oid is None:
            return
        self.real = {"oid": oid, "ticker": mk.ticker, "side": side, "price": px, "placed": now,
                     "event": m["event_ticker"], "base": base, "n": n}
        self.event("signal", f"bid {n} {'Yes' if side == 'up' else 'No'} on {_label(m)} at {px * 100:.0f}¢ "
                             f"({(mk.close - now) / 60:.0f} min left)", real=True)

    async def _manage_real(self, live, ms, now, can_place):
        pe = self.real
        mk = self.markets.get(pe["ticker"])
        got = (live.pos(mk).shares[pe["side"]] - pe["base"]) if mk else 0           # real fills land here via live.sync()
        if got >= 1 and mk:
            self.entered.add(pe["event"])
            self.real_hold[pe["ticker"]] = (mk, pe["side"], pe["event"])
        m = next((x for x in ms if x["ticker"] == pe["ticker"]), None)
        sp = side_prices(m) if m else None
        gone = pe["oid"] not in live.orders
        in_band = sp and sp[0] == pe["side"] and config.HOURLY_MIN_PRICE - 0.02 <= sp[2] <= config.HOURLY_MAX_PRICE + 0.02
        if got >= pe["n"] or gone or not in_band or not can_place or now - pe["placed"] >= config.HOURLY_WAIT_S \
                or (mk and mk.close - now < config.HOURLY_END_S):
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

    # ---------- dashboard ----------
    def _show(self, event, left, ms, p, now, spot=None, sigma=None):
        m = p[0] if p else None
        checks = [{"label": f"Last {config.HOURLY_START_MIN} min of the hour (not the final {config.HOURLY_END_S}s)",
                   "ok": config.HOURLY_END_S <= left <= config.HOURLY_START_MIN * 60, "val": f"{left / 60:.0f} min left"},
                  {"label": f"A favorite at {config.HOURLY_MIN_PRICE * 100:.0f}-{config.HOURLY_MAX_PRICE * 100:.0f}¢ with a tight spread",
                   "ok": bool(p), "val": f"{_label(m)} {('Yes' if p[1] == 'up' else 'No')} {p[3] * 100:.0f}¢" if p else "–"}]
        if config.HOURLY_USE_MODEL:
            edge = None
            if p and spot and sigma:
                pu = fair_prob_above(spot, _strike(m), left, sigma)
                if pu is not None:
                    ps = pu if p[1] == "up" else 1 - pu
                    edge = ps - p[3]
            checks.append({"label": "Fair value beats the price (model edge)",
                           "ok": edge is not None and edge >= config.HOURLY_MIN_EDGE - 1e-9,
                           "val": "–" if edge is None else f"{edge * 100:+.1f}¢"})
        checks.append({"label": "One trade per hour", "ok": event not in self.entered, "val": ""})
        if p:
            held = now - self.since.get((m["ticker"], p[1]), now)
            checks.append({"label": f"Holds for {config.HOURLY_CONFIRM_S}s", "ok": held >= config.HOURLY_CONFIRM_S,
                           "val": f"{min(held, config.HOURLY_CONFIRM_S):.0f}s"})
        status = ("bid resting" if self.pending else "bought this hour" if event in self.entered
                  else "watching" if p else "waiting for the last minutes" if left > config.HOURLY_START_MIN * 60
                  else "no favorite in range")
        self.view = {"status": status, "hour": event, "left": round(left), "checks": checks,
                     "pick": {"strike": _label(m), "side": p[1], "ask": p[3]} if p else None}

    def state(self):
        real_ex = self._real_ex()
        if real_ex is not None:                           # real money: hourly rows out of the shared live log
            rows = [r for r in real_ex.settled if "hourly" in (r.get("strategies") or "")]
            cost = sum(r["cost"] for r in rows)
            contracts = sum(max(r["up"], r["down"]) for r in rows)
            return {**self.view, "enabled": config.ENABLE_HOURLY, "paper": False, "mode": real_ex.mode_name(),
                    "balance": round(real_ex.balance, 2), "start": None, "vault": round(real_ex.vault.locked, 2),
                    "trades": len(rows), "wins": sum(1 for r in rows if r["pnl"] > 0),
                    "pnl": round(sum(r["pnl"] for r in rows), 2),
                    "avg_price": round(cost / contracts, 3) if contracts else None,
                    "open": len(self.real_hold), "recent": rows[-8:][::-1]}
        rows = [r for r in self.ex.settled]
        n = len(rows)
        cost = sum(r["cost"] for r in rows)
        contracts = sum(max(r["up"], r["down"]) for r in rows)
        wins = sum(1 for r in rows if r["pnl"] > 0)
        return {**self.view, "enabled": config.ENABLE_HOURLY, "paper": True, "balance": round(self.ex.balance, 2),
                "start": config.HOURLY_PAPER_BALANCE, "vault": round(self.ex.vault.locked, 2),
                "trades": n, "wins": wins, "pnl": round(sum(r["pnl"] for r in rows), 2),
                "avg_price": round(cost / contracts, 3) if contracts else None,
                "open": sum(1 for p in self.ex.positions.values() if p.shares["up"] > 0 or p.shares["down"] > 0),
                "recent": rows[-8:][::-1]}


def _ts(s):
    from datetime import datetime
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


def _label(m):
    if not m:
        return "–"
    k = _f(m.get("floor_strike"))
    return f"above ${math.ceil(k):,.0f}" if k else m.get("ticker", "")
