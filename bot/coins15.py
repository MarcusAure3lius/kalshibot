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
- The 99¢ take-profit is off here: closing at 99¢ gives back the 1¢ that is the whole edge.

Real money by default (each coin's 'paper money' switch is off), but every coin starts turned OFF.
It only places real orders while the bot is Started in live/demo mode; in paper mode it paper-trades.
"""
import time

import config
from bot.coins import CoinFav
from bot.hourly import side_prices, _ts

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
    def __init__(self, coin, series, events=None):
        self.coin15 = coin
        self._mkts_at, self._open_mkts = 0.0, []
        super().__init__(f"{coin} 15m", series, events)   # "ETH 15m": the name on events and the card

    def _tag(self):
        return f"{self.coin15.lower()}15"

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
        return max(1, int(config.C15_CONTRACTS))

    def _confirm_s(self):
        return config.C15_CONFIRM_S

    def _wait_s(self):
        return config.C15_WAIT_S

    def _end_s(self):
        return config.C15_END_S

    def _poll_s(self):
        return config.C15_POLL_S

    # ---- no 99¢ take-profit: closing at 99¢ gives back the edge ----
    async def _manage_tp_paper(self, ex, ms, now):
        return

    async def _manage_tp_real(self, live, now):
        return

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
                   real_setting=not self.paper(),       # the switch; "paper" above is what it's trading now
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


class Coins15:
    """Runs the ETH / SOL / XRP 15-minute late-favorite bots together."""
    def __init__(self, events=None):
        self.bots = [Coin15Fav(c, s, events) for c, s in COINS15]

    async def run(self, client, fees):
        await __import__("asyncio").gather(*(b.run(client, fees) for b in self.bots))

    def state(self):
        return [b.state() for b in self.bots]
