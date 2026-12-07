"""15-minute ETH / SOL / XRP late favorite (Kalshi's KXETH15M, KXSOL15M, KXXRP15M up/down markets).

Same idea as the BTC late favorite, without a model: near the end of each 15-minute window, if one side
is a heavy favorite (95-99¢ by default) with a tight spread, rest a bid 1¢ over the best bid (no fee) and
hold it to settlement. One trade per coin per window.

Why these numbers (research/coin15_edge.py, 3,000 windows per coin, Nov 4 to Dec 6, 2026):
- Favorites near 90¢ in the last few minutes LOST money on all three coins, buying the ask or bidding
  (about -0.5¢ to -4¢ a contract). Kalshi prices them about right, a little high.
- 95-99¢ favorites with 3 to 2 minutes left, bought with a resting bid, were the only setup that was
  positive on all three coins in the newest third of the data: about +1¢ a contract (ETH +1.2, SOL +1.3,
  XRP +1.0) and roughly break-even on the older two thirds. Small, and one month of data.
- Buying the ask (paying the fee) lost on every band, so this setup only bids.
- The 99¢ take-profit (TP_PRICE) is on, as for the other setups.
- Stop loss (C15_STOP_LOSS, 25¢ by default): if the favorite falls 25¢ under the entry price, the bot closes
  by buying the other side at the next price available (up to 5¢ past the ask), retried every check.
  Not backtested: set it to 0 to turn it off.

Real money by default (each coin's 'paper money' switch is off), but every coin starts turned OFF.
It only places real orders while the bot is Started in live/demo mode; in paper mode it paper-trades.
"""
import time
import types

import config
from bot.coins import CoinFav
from bot.stoplog import StopLog
from bot.hourly import side_prices, _ts, _side_ask

COINS15 = [("ETH", "KXETH15M"), ("SOL", "KXSOL15M"), ("XRP", "KXXRP15M")]


def pick15(markets, seconds_left, lo, hi, max_spread, start_s, end_s):
    """The favorite side of the window's market if it's priced lo-hi with a tight spread inside the
    entry window. Returns (market dict, side, bid, ask) or None."""
    if not (end_s <= seconds_left <= start_s):
        return None
    for m in markets:
        sp = side_prices(m)
        if not sp:
            continue
        side, bid, ask = sp
        if not (lo - 1e-9 <= ask <= hi + 1e-9):
            continue
        if ask - bid > max_spread + 1e-9:
            continue
        return m, side, bid, ask
    return None


class Coin15Fav(CoinFav):
    SUFFIX = ""                                           # the scalper subclass adds " Scalper"

    def __init__(self, coin, series, events=None):
        self.coin15 = coin
        self._mkts_at, self._open_mkts = 0.0, []
        super().__init__(f"{coin} 15m{self.SUFFIX}", series, events)   # "ETH 15m": the name on events and the card

    def _tag(self):
        return f"{self.coin15.lower()}15"

    def _name(self):
        return f"{self.coin15} 15m"

    def _paper_balance(self):
        return config.C15_PAPER_BALANCE

    # ---- config (read live) ----
    def enabled(self):
        return bool(getattr(config, f"ENABLE_{self.coin15}15", False))

    def paper(self):
        return bool(getattr(config, f"{self.coin15}15_PAPER", False))

    def target(self):
        return (config.C15_MIN_PRICE + config.C15_MAX_PRICE) / 2

    def _pick(self, ms, left):
        return pick15(ms, left, config.C15_MIN_PRICE, config.C15_MAX_PRICE, config.C15_MAX_SPREAD,
                      config.C15_START_S, config.C15_END_S)

    def _min_px(self):
        return config.C15_MIN_PRICE

    def _max_px(self):
        return min(0.99, config.C15_MAX_PRICE)

    def _contracts(self):
        return 1                                           # always one contract a trade, not a setting

    def _confirm_s(self):
        return config.C15_CONFIRM_S

    def _wait_s(self):
        return config.C15_WAIT_S

    def _end_s(self):
        return config.C15_END_S

    def _poll_s(self):
        return config.C15_POLL_S

    # ---- stop loss first, then the shared 99¢ take-profit (TP_PRICE) ----
    def _stop(self):
        """This coin's stop loss: its own setting (ETH15_STOP_LOSS) when it has one and it is above 0,
        otherwise the shared 15-min coins setting."""
        own = getattr(config, f"{self.coin.split()[0].upper()}15_STOP_LOSS", None)
        return own if own is not None and own > 0 else config.C15_STOP_LOSS

    def _stop_hit(self, m, side, pos):
        """The other side's ask when the held side has fallen C15_STOP_LOSS or more under what was paid."""
        stop = self._stop()
        if stop <= 0 or not m or pos.shares[side] < 1e-9:
            return None
        oa = _side_ask(m, "down" if side == "up" else "up")      # what closing costs: the other side's ask
        if oa is None:
            return None
        entry = pos.cost[side] / pos.shares[side]
        # holding is worth about 1 - oa; stop once that is `stop` or more under the entry price
        return oa if (1 - oa) <= entry - stop + 1e-9 else None

    async def _stop_out(self, ex, mk, side, n, oa, now, real):
        """Close by buying the other side at whatever is available (up to 5¢ past the ask): a taker buy that
        pairs the contract with its opposite and locks in the loss. A miss is retried on the next check."""
        from bot.strategies import TakerOrder
        other = "down" if side == "up" else "up"
        limit = min(0.99, round(oa + 0.05, 2))
        book = types.SimpleNamespace(best_ask=oa, asks={oa: 1e9}, ask_levels=lambda: [(oa, 1e9)])
        ex.fill_reason = f"{int(round(self._stop() * 100))}¢ stop loss"
        pos = ex.pos(mk)
        entry = pos.cost[side] / pos.shares[side] if pos.shares[side] > 1e-9 else 0.0
        before = pos.cost[other]
        got = await ex.buy_taker(mk, TakerOrder(f"exit-stop-loss:{self.mode_tag}", other, float(n), limit, oa, 0.0,
                                                "stop loss"), book)
        if got:
            if not hasattr(self, "stoplog"):
                self.stoplog = StopLog(self.mode_tag, self.coin)
            self.stoplog.add(mk.ticker, real, side, int(got), entry, pos.cost[other] - before,
                             mk.close - now, mk.close)
            self.event("exit", f"stop loss: sold {got:g} {'Yes' if side == 'up' else 'No'} on {mk.ticker} "
                               f"(closed with the other side at {oa * 100:.0f}¢)", real=real)
        return got

    async def _manage_tp_paper(self, ex, ms, now):
        for tk, pos in list(ex.positions.items()):
            up, dn = pos.shares["up"], pos.shares["down"]
            side = "up" if up - dn > 1e-9 else "down" if dn - up > 1e-9 else None
            mk = self.markets.get(tk)
            if side is None or not mk or mk.close - now < 1:
                continue
            m = next((x for x in ms if x["ticker"] == tk), None)
            oa = self._stop_hit(m, side, pos)
            if oa is not None:
                await self._stop_out(ex, mk, side, int(abs(up - dn) + 1e-9), oa, now, False)
                self._save()
        await super()._manage_tp_paper(ex, ms, now)                    # then the 99¢ take-profit bid

    async def _manage_tp_real(self, live, now):
        ms = getattr(self, "_ms", [])
        for tk, (mk, side, event) in list(self.real_hold.items()):
            if now >= getattr(mk, "close", 0) - 1:
                continue
            other = "down" if side == "up" else "up"
            pos = live.pos(mk)
            open_n = int(pos.shares[side] - pos.shares[other] + 1e-9)
            if open_n < 1:
                continue
            m = next((x for x in ms if x["ticker"] == tk), None)
            oa = self._stop_hit(m, side, pos)
            if oa is not None:
                await self._stop_out(live, mk, side, open_n, oa, now, True)
        await super()._manage_tp_real(live, now)                       # then the 99¢ take-profit bid

    # ---- did the stops help? score each one once its market settles ----
    async def _score_stops(self, client, now):
        log = getattr(self, "stoplog", None)
        if log is None:
            log = self.stoplog = StopLog(self.mode_tag, self.coin)
        for tk in log.due(now):
            try:
                winner, _ = await client.result(tk)
            except Exception:
                continue
            if not winner:
                continue
            row = log.finish(tk, winner)
            if row:
                d = row["difference"]
                self.event("info", f"stop loss check {tk}: {'saved' if d > 0 else 'cost' if d < 0 else 'broke even'} "
                                   f"${abs(d):.2f} versus holding ({'Yes' if winner == 'up' else 'No'} won)",
                           real=row["mode"] == "real")

    async def _settle_due(self, ex, client, now):
        await super()._settle_due(ex, client, now)
        await self._score_stops(client, now)

    async def _settle_real(self, live, client, now):
        await super()._settle_real(live, client, now)
        await self._score_stops(client, now)

    # ---- the window's market ----
    async def _current_event(self, client, now):
        if now - self._mkts_at > 20 or not any(c > now for _, c in self._open_mkts):
            d = await client._req("GET", "/markets", params={"series_ticker": self.series,
                                                             "status": "open", "limit": 20})
            self._open_mkts = [(m["event_ticker"], _ts(m["close_time"])) for m in d.get("markets", [])
                               if m.get("close_time")]
            self._mkts_at = now
        best = (None, None)
        for ev, c in self._open_mkts:
            if now < c <= now + config.WINDOW_SECONDS + 30 and (best[1] is None or c < best[1]):
                best = (ev, c)
        return best

    # ---- dashboard ----
    def _show(self, event, left, p, now):
        lo, hi = config.C15_MIN_PRICE, config.C15_MAX_PRICE
        st, en = config.C15_START_S, config.C15_END_S
        checks = [{"label": f"Between {st / 60:g} and {en / 60:g} min left", "ok": en <= left <= st,
                   "val": f"{int(left) // 60}:{int(left) % 60:02d} left"},
                  {"label": f"Favorite at {lo * 100:.0f}-{hi * 100:.0f}¢, tight spread", "ok": bool(p),
                   "val": f"{'Up' if p[1] == 'up' else 'Down'} {p[3] * 100:.0f}¢" if p else "–"},
                  {"label": "One trade per window", "ok": event not in self.entered, "val": ""}]
        if p:
            held = now - self.since.get((p[0]["ticker"], p[1]), now)
            checks.append({"label": f"Holds for {self._confirm_s()}s", "ok": held >= self._confirm_s(),
                           "val": f"{min(held, self._confirm_s()):.0f}s"})
        resting = self.real or self.pending
        status = ("bid resting" if resting else "bought this window" if event in self.entered
                  else "watching" if p else "waiting for the last minutes" if left > st
                  else "no favorite in range")
        self.view = {"status": status, "hour": event, "left": round(left), "checks": checks,
                     "pick": {"strike": "", "side": p[1], "ask": p[3]} if p else None}

    def state(self):
        out = super().state()
        out.update(coin=self.coin, key=f"{self.coin15.lower()}15", window=out.get("hour"),
                   band=[config.C15_MIN_PRICE, config.C15_MAX_PRICE])
        if out.get("paper"):
            out["start"] = config.C15_PAPER_BALANCE
        return out

    async def _step_core(self, client, fees, now, live, can_place):
        event, close = await self._current_event(client, now)
        if not event:
            self.view.update(status="no 15-minute market open", pick=None, checks=[], hour=None)
            return
        await super()._step_core(client, fees, now, live, can_place)


def pick_scalp(markets, seconds_left, lo, hi, max_spread, min_left_s, max_left_s):
    """The cheap side of the window's market if it has fallen into lo-hi early in the window with a tight
    spread. Returns (market dict, side, bid, ask) or None. Takes the side closest to the middle of the band."""
    if not (min_left_s <= seconds_left <= max_left_s):
        return None
    best, key = None, None
    for m in markets:
        yb, ya = _f(m.get("yes_bid_dollars")), _f(m.get("yes_ask_dollars"))
        if yb is None or ya is None or ya >= 1 or ya <= 0:
            continue
        for side, bid, ask in (("up", yb, ya), ("down", round(1 - ya, 4), round(1 - yb, 4))):
            if bid <= 0 or not (lo - 1e-9 <= ask <= hi + 1e-9) or ask - bid > max_spread + 1e-9:
                continue
            k = abs(ask - (lo + hi) / 2)
            if key is None or k < key:
                best, key = (m, side, bid, ask), k
    return best


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


class Coin15Scalper(Coin15Fav):
    """Early Scalper for a 15-minute coin: early in the window, if a side has fallen to ES_MIN_PRICE-ES_MAX_PRICE
    (25-30¢), rest a bid on it; once bought, rest a bid on the OTHER side that closes the pair when the bought
    side is worth ES_TAKE_PROFIT (18¢) more than it cost. No stop loss of any kind: if the bounce never comes it
    is held to settlement. Shares the Early Scalper numbers with the BTC setup. Off to start, paper by default."""
    SUFFIX = " Scalper"

    def _tag(self):
        return f"{self.coin15.lower()}15s"

    def _name(self):
        return f"{self.coin15} 15m Scalper"

    def enabled(self):
        return bool(getattr(config, f"ENABLE_{self.coin15}15S", False))

    def paper(self):
        return bool(getattr(config, f"{self.coin15}15S_PAPER", True))

    def target(self):
        return (config.ES_MIN_PRICE + config.ES_MAX_PRICE) / 2

    def _pick(self, ms, left):
        return pick_scalp(ms, left, config.ES_MIN_PRICE, config.ES_MAX_PRICE, config.C15_MAX_SPREAD,
                          config.ES_MIN_LEFT_S, config.WINDOW_SECONDS)

    def _min_px(self):
        return config.ES_MIN_PRICE

    def _max_px(self):
        return config.ES_MAX_PRICE

    def _end_s(self):
        return config.ES_MIN_LEFT_S                       # a bid not filled by then is canceled

    # take-profit: its own target above what it paid, never a stop
    def _tp_enabled(self):
        return config.ES_TAKE_PROFIT > 0

    def _tp_other_px(self, pos, side):
        avg = pos.cost[side] / pos.shares[side] if pos.shares[side] > 1e-9 else 0.0
        return round(1 - min(0.99, avg + config.ES_TAKE_PROFIT), 4)

    def _tp_label(self):
        return f"{int(round(config.ES_TAKE_PROFIT * 100))}¢ scalp take-profit"

    def _stop_hit(self, m, side, pos):
        return None                                       # no stop loss, ever

    def _ask_of(self, m, side):
        return _side_ask(m, side)                         # the cheap side is not the favorite

    async def _manage_tp_paper(self, ex, ms, now):
        await CoinFav._manage_tp_paper(self, ex, ms, now)

    async def _manage_tp_real(self, live, now):
        await CoinFav._manage_tp_real(self, live, now)

    def _show(self, event, left, p, now):
        lo, hi = config.ES_MIN_PRICE, config.ES_MAX_PRICE
        early = config.ES_MIN_LEFT_S <= left <= config.WINDOW_SECONDS
        checks = [{"label": f"At least {config.ES_MIN_LEFT_S // 60} min left", "ok": early,
                   "val": f"{int(left) // 60}:{int(left) % 60:02d} left"},
                  {"label": f"A side at {lo * 100:.0f}-{hi * 100:.0f}¢, tight spread", "ok": bool(p),
                   "val": f"{'Up' if p[1] == 'up' else 'Down'} {p[3] * 100:.0f}¢" if p else "–"},
                  {"label": "One trade per window", "ok": event not in self.entered, "val": ""}]
        if p:
            held = now - self.since.get((p[0]["ticker"], p[1]), now)
            checks.append({"label": f"Holds for {self._confirm_s()}s", "ok": held >= self._confirm_s(),
                           "val": f"{min(held, self._confirm_s()):.0f}s"})
        resting = self.real or self.pending
        status = ("bid resting" if resting else "bought this window" if event in self.entered
                  else "watching" if p else "waiting for a side to fall" if early else "too late in the window")
        self.view = {"status": status, "hour": event, "left": round(left), "checks": checks,
                     "pick": {"strike": "", "side": p[1], "ask": p[3]} if p else None}

    def state(self):
        out = super().state()
        out.update(key=f"{self.coin15.lower()}15s", band=[config.ES_MIN_PRICE, config.ES_MAX_PRICE],
                   target=config.ES_TAKE_PROFIT)
        return out


class Coins15Scalp:
    """Runs the ETH / SOL / XRP 15-minute Early Scalper bots together."""
    def __init__(self, events=None):
        self.bots = [Coin15Scalper(c, s, events) for c, s in COINS15]

    async def run(self, client, fees):
        await __import__("asyncio").gather(*(b.run(client, fees) for b in self.bots))

    def state(self):
        return [b.state() for b in self.bots]


class Coins15:
    """Runs the ETH / SOL / XRP 15-minute late-favorite bots together."""
    def __init__(self, events=None):
        self.bots = [Coin15Fav(c, s, events) for c, s in COINS15]

    async def run(self, client, fees):
        await __import__("asyncio").gather(*(b.run(client, fees) for b in self.bots))

    def state(self):
        return [b.state() for b in self.bots]
