"""BTC 1hr Pro (PAPER ONLY): one model-checked late favorite per hour on Kalshi's hourly BTC ladder (KXBTCD).

What it does, and why (research/hourly_pro_bt.py: Kalshi 1-minute candles for 215 hours, Nov 24 - Dec 6 2026,
the 24 busiest strikes an hour, tuned on the older two thirds, checked on the newest third, buying the ask
and paying the fee, so no fill luck is assumed):
  * A plain "buy any strike the bot's BTC model likes" test did NOT hold up (my first run looked like +18c
    a trade and was a one-minute look-ahead in the price data; fixed). Do not expect model-only trading to pay.
  * What did hold in both parts of the data: favorites at 88-94c with 3 to 5 minutes left, BUT only when the
    bot's own BTC model also says the favorite is worth at least what it costs. Without the model filter the
    same band averaged about +2c a contract; with it +3c to +8c, positive in both parts. 6+ minutes left
    and under 2 minutes left were negative in places. Samples are small (30 to 60 trades per setting), so
    judge it in paper first.
Model: P(BTC settles above strike) = Phi(ln(spot/strike) / (sigma * sqrt(T - 40s))), sigma from BTC's 1-minute
moves over the last 30 minutes; the -40s is the variance removed by Kalshi settling on the average of the last
60 seconds of BRTI. Edge = side probability - ask.

Trades its own paper money next to everything else. It only ever uses a PaperExchange: no code path here can
send an order to Kalshi.
"""
import math
import time

import config
from bot.hourly_multi import HourlyMulti, side_prices, _f, _label
from bot.model import norm_cdf

MODE_NAME = "hourly-pro-paper"


def model_p_up(spot, strike, seconds_left, sigma_ps, mult=1.0):
    """P(settle above strike). None without spot/vol."""
    if not spot or not strike or not sigma_ps or seconds_left <= 0:
        return None
    t = max(seconds_left - 40.0, 20.0)
    sd = sigma_ps * mult * math.sqrt(t)
    if sd <= 1e-12:
        return 1.0 if spot >= strike else 0.0
    return min(max(norm_cdf(math.log(spot / strike) / sd), 0.0005), 0.9995)


def choose(markets, left, held, spot, sigma):
    """(market, side, bid, ask, edge) to buy now, or None; plus why not."""
    if not (config.HP_END_S <= left <= config.HP_START_S):
        return None, "outside its time slot"
    hi = min(config.HP_MAX_PRICE, (config.MAX_BUY_PRICE - 0.01) if config.MAX_BUY_PRICE else 1.0)
    best, key, why = None, None, "no favorite in the band"
    for m in markets:
        sp = side_prices(m)
        if not sp:
            continue
        side, bid, ask = sp
        if not (config.HP_MIN_PRICE - 1e-9 <= ask <= hi + 1e-9):
            continue
        if ask - bid > config.HP_MAX_SPREAD + 1e-9:
            why = "spread too wide"
            continue
        if m["ticker"] in held:
            why = "already held"
            continue
        edge = None
        if config.HP_USE_MODEL:
            p = model_p_up(spot, _f(m.get("floor_strike")), left, sigma, config.HP_VOL_MULT)
            if p is None:
                why = "waiting for BTC price and volatility"
                continue
            edge = (p if side == "up" else 1 - p) - ask
            if edge < config.HP_MIN_EDGE - 1e-9:
                why = "model says it is worth less than the price"
                continue
        k = (-(edge if edge is not None else 0.0), -(_f(m.get("volume_fp")) or 0))
        if key is None or k < key:
            best, key = (m, side, bid, ask, edge), k
    return best, ("" if best else why)


class HourlyPro(HourlyMulti):
    MODE = MODE_NAME
    STATE_KEY = "HP_STATE_FILE"
    BALANCE_KEY = "HP_PAPER_BALANCE"
    LABEL = "BTC 1hr Pro (paper)"

    def __init__(self, events=None):
        self.sampler = None                               # the runner sets this: BTC price + volatility
        super().__init__(events)

    def _room(self, event):
        if self.buys[event] >= 1 or self._committed(event) > 0:
            return False, "already traded this hour"
        if self.ex.balance < 0.99:
            return False, "out of paper money"
        return True, ""

    def _size(self, event, price):
        n = max(1, int(config.HP_CONTRACTS))
        if config.ONE_CONTRACT_ONLY:
            n = 1
        return max(0, min(n, int(self.ex.balance / price + 1e-9)))

    async def step(self, client, fees, now):
        await self._settle_due(client, now)
        if not config.ENABLE_HOURLY_PRO:
            self.view.update(status="off", legs=[], pick=None, checks=[])
            return
        event, close = await self._current_event(client, now)
        if not event:
            self.view.update(status="no hourly market open", legs=[], hour=None, pick=None, checks=[])
            return
        ms = (await client._req("GET", "/markets", params={"event_ticker": event, "limit": 200})).get("markets", [])
        ms = [m for m in ms if m.get("status") in ("active", "open")]
        if not ms:
            return
        left = close - now
        spot = sigma = None
        if self.sampler is not None and getattr(self.sampler, "samples", None):
            spot = self.sampler.samples[-1][1]
            sigma = self.sampler.sigma_minutes(now)
        held = {tk for tk, p in self.ex.positions.items() if p.shares["up"] > 0 or p.shares["down"] > 0}
        p, why = choose(ms, left, held, spot, sigma)
        room, why_room = self._room(event)
        checks = [{"label": "in its window", "ok": config.HP_END_S <= left <= config.HP_START_S,
                   "val": f"{left / 60:.1f} min left (acts {config.HP_START_S / 60:.1f}-{config.HP_END_S / 60:.1f})"},
                  {"label": "a favorite in the price band", "ok": bool(p) or why not in ("no favorite in the band", "outside its time slot"),
                   "val": f"{config.HP_MIN_PRICE * 100:.0f}-{config.HP_MAX_PRICE * 100:.0f}¢"},
                  {"label": "BTC model agrees", "ok": bool(p) and (p[4] is not None or not config.HP_USE_MODEL),
                   "val": (f"edge {p[4] * 100:+.1f}¢" if p and p[4] is not None else why if why else "")},
                  {"label": "one trade an hour", "ok": room, "val": why_room or "free"}]
        pick = None
        status = "watching" if left <= config.HP_START_S + 60 else "waiting for the last minutes"
        if p:
            m, side, bid, ask, edge = p
            key = (m["ticker"], side)
            self.since = {key: self.since.get(key, now)}
            held_s = now - self.since[key]
            pick = {"strike": _label(m), "side": side, "ask": ask, "edge": edge, "held_s": round(held_s)}
            checks.append({"label": "pick holds", "ok": held_s >= config.HP_CONFIRM_S, "val": f"{held_s:.0f}/{config.HP_CONFIRM_S}s"})
            if room and held_s >= config.HP_CONFIRM_S:
                leg = {"name": "pro", "lo": config.HP_MIN_PRICE, "hi": min(config.HP_MAX_PRICE, ask)}
                if await self._place(client, fees, m, side, leg, event, now):
                    status = "bought this hour"
        else:
            self.since.clear()
        if not room and why_room == "already traded this hour":
            status = "bought this hour"
        self.view = {"status": status, "hour": event, "left": round(left), "pick": pick, "checks": checks,
                     "spot": round(spot, 2) if spot else None, "sigma_bp_s": round(sigma * 1e4, 3) if sigma else None,
                     "buys_this_hour": self.buys[event]}

    async def _place(self, client, fees, m, side, leg, event, now):
        """Buy at the ask (pays the fee), never above the band's top or the global cap."""
        from bot.kalshi import parse_market
        mk = parse_market(m, fees)
        book = (await client.books(mk.ticker))[side]
        if book.best_ask is None:
            return False
        return await self._take(mk, book, side, leg, event, now, _label(m))

    def open_bets(self):
        from bot.openbets import bet_row
        from bot.hourly_multi import _label_tk
        rows = []
        for tk, pos in self.ex.positions.items():
            r = bet_row("BTC 1hr Pro", False, tk, pos, _label_tk(tk), None, self.closes.get(tk))
            if r:
                rows.append(r)
        return rows

    def state(self):
        d = super().state()
        d.update(enabled=config.ENABLE_HOURLY_PRO, start=config.HP_PAPER_BALANCE)
        return d
