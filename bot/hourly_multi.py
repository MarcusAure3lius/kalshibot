"""Hourly ladder (DRAFT, PAPER ONLY): several small buys per hour on Kalshi's hourly BTC ladder (KXBTCD).

Dec 5 sizing/entry tuning (research/hourly_sizing.py, 322 hours Nov 21 - Dec 5, tuned on the older
2/3, checked on the newest 1/3, bids only counted as filled if a trade printed through them):
  * The 70-90c high leg lost on the newest third (-$0.12 an hour at 1 contract a buy) and the
    "edge" from resting bids mostly disappeared once fills had to be earned. Both are off now.
  * What held up in both parts: 95-99c favorites, last 5 minutes, buying the ask: +0.8c a contract
    tuned, +0.7c on the newest third, worst hour -$0.94 at 1 contract a buy.
  * Size: 10% of the balance a buy, 50% an hour, compounding, with half of each winning hour to the
    vault: $100 -> $144 over the 322 hours, deepest drop 20%. 20% a buy made $153 but dropped 38%,
    and lost money if the edge is 0.5c smaller than measured. 10% stayed positive in that case ($108).
    Profit per hour is still small; size is what turns +0.7c into dollars, and also what makes a bad
    hour hurt.

Dec 5, later: on request the buying band is 80-90c (near 85c) from 10 minutes left, the price must hold
5 seconds, and the 95-99c leg is off. In the same test 80-90c buying the ask lost: 10% a buy took
$100 to $81 over 322 hours (worst drop 37%), and to $57 on the newest third. Judge it in paper.

Status: rough draft for review. It is on by default, runs next to the 15-minute bot, trades only its own paper money, and has no
code path that can send an order to Kalshi (it only ever uses a PaperExchange).

What the data said (research/hourly_multibuy.py: Kalshi 1-minute candles for 262 hours,
Nov 24 - Dec 5 2026, the 24 busiest strikes each hour; full table in research/README.md):
  * The tilt lives in HIGH-priced favorites late in the hour. Favorites at 90-99c in the last
    10 minutes won more often than their price in the older half, the newer half, and each third.
    70-90c favorites were positive on average but swung (one third of the data went negative).
  * Buying the SAME strike again later made things worse: -0.9c a contract for a 20/15/10/5/3-minute
    ladder vs +3.6c for one buy. A favorite still at 75-94c with 5 minutes left is one that stalled
    instead of running to 97c+. Pyramiding (add as it rises) and buying every minute also lost.
  * Spreading buys over DIFFERENT strikes, one a minute, kept the per-contract edge and multiplied
    the contracts it applies to. Both legs below together: +2.6c a contract as a resting bid
    (+-0.4c), +1.2c even buying the ask after the fee, about 7.5 buys an hour, positive in every
    third of the data, 47 of 262 hours lost money, worst hour -$3.34 at 1 contract a buy.
  * Early in the hour (30-60 minutes left) favorites lost. Longshots lost.
  * Strikes in the same hour all depend on the same BTC price, so an hour's buys win or lose
    together. A sharp late move can take out every rung at once: that is the main risk, and why
    the hourly budget cap exists.
  * Kalshi's prices across strikes were never inconsistent enough to lock a riskless profit after
    fees (Yes on a lower strike + No on a higher one) in 1.4M strike-pair minutes. That scanner is
    kept, off.
  * Caveat: the resting-bid numbers assume a bid at the best bid fills. Real bids on favorites
    tend to fill when the price is dipping, so expect less than +2.6c. The ask-buying number
    (+1.2c) has no fill assumption. 11 days of data is still short: judge it in paper first.
  * Dec 5: the high leg was widened from 90-98c (near 95c) to 70-90c (near 80c) on request. On the
    same data the 70-90c leg alone: +2.5c +-1.3 as a bid, +0.2c buying the ask, older half +5.2c,
    newer half -0.2c, last third -1.0c. Both legs together: +2.1c +-0.8 as a bid, +0.3c at the ask,
    107 of 262 hours lost money, worst hour -$3.78. Weaker and less steady than the 90-98c version.

How it trades (each pass, every HOURLY_POLL_S seconds):
  1. Settle anything due. The vault locks VAULT_SHARE of each hour's NET profit (not each strike's).
  2. For each leg (high, on by default: 80-90c near 85c from 10 min left; top, off: 95-99c near 97c
     from 5 min left), inside its time slot, at most one new buy per HM_GAP_S seconds:
     pick the strike whose favorite is closest to the leg's target price, in the leg's band,
     spread <= HM_MAX_SPREAD, not already held this hour, and not falling (it lost no more than
     HM_MAX_DROP over the last HM_DROP_LOOKBACK_S seconds). It must hold for HM_CONFIRM_S.
  3. Entry (HM_ENTRY): "ask" (default) buys at the asking price and pays the fee, never over the
     leg's max. "bid" rests a bid one cent over the best bid and cancels it after HM_WAIT_S.
     "bid_then_ask" tries the bid first and buys the ask if it didn't fill.
  4. Size (HM_SIZE_PCT): each buy spends that share of the tradable balance (default 10%), cut to
     what's left of the hour's budget (HM_HOUR_BUDGET_PCT, default 50%) and the cash. The vault is
     never counted, so size grows with wins and shrinks after losses.
  5. Stop buying for the hour once HM_MAX_BUYS buys happened or the hour's budget is used.
"""
import asyncio
import collections
import json
import math
import os
import time
import types

import config
from bot.exchange import PaperExchange, position_from_dict, position_to_dict
from bot.kalshi import parse_market
from bot.vault import Vault

MODE_NAME = "hourly-multi-paper"


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def legs():
    """The buy legs, from settings. Each: name, time slot, price band, target, contracts."""
    out = []
    if config.HM_HIGH_ON:
        out.append(dict(name="high", start=config.HM_HIGH_START_MIN * 60, end=config.HM_END_S,
                        lo=config.HM_HIGH_MIN, hi=config.HM_HIGH_MAX, target=config.HM_HIGH_TARGET))
    if config.HM_TOP_ON:
        out.append(dict(name="top", start=config.HM_TOP_START_MIN * 60, end=config.HM_END_S,
                        lo=config.HM_TOP_MIN, hi=config.HM_TOP_MAX, target=config.HM_TOP_TARGET))
    if config.HM_MID_ON:
        out.append(dict(name="mid", start=config.HM_MID_START_MIN * 60, end=config.HM_MID_END_MIN * 60,
                        lo=config.HM_MID_MIN, hi=config.HM_MID_MAX, target=config.HM_MID_TARGET))
    return out


def side_prices(m):
    """(favorite side 'up'/'down', its bid, its ask) from a /markets row. 'up' = Yes."""
    yb, ya = _f(m.get("yes_bid_dollars")), _f(m.get("yes_ask_dollars"))
    if yb is None or ya is None or yb <= 0 or ya >= 1:
        return None
    if (yb + ya) / 2 >= 0.5:
        return "up", yb, ya
    return "down", round(1 - ya, 4), round(1 - yb, 4)


def choose(markets, leg, left, held, history, now):
    """The strike this leg should buy now, or None, plus the reason nothing qualified.
    Returns ((market, side, bid, ask), why)."""
    if not (leg["end"] <= left <= leg["start"]):
        return None, "outside its time slot"
    best, key, why = None, None, "no favorite in the band"
    for m in markets:
        sp = side_prices(m)
        if not sp:
            continue
        side, bid, ask = sp
        if not (leg["lo"] - 1e-9 <= ask <= leg["hi"] + 1e-9):
            continue
        if ask - bid > config.HM_MAX_SPREAD + 1e-9:
            why = "spread too wide"
            continue
        if m["ticker"] in held:
            why = "the strikes in the band are already held"
            continue
        if falling(history.get(m["ticker"]), side, ask, now):
            why = "favorite is falling"
            continue
        k = (abs(ask - leg["target"]), -(_f(m.get("volume_fp")) or 0))
        if key is None or k < key:
            best, key = (m, side, bid, ask), k
    return best, ("" if best else why)


def falling(hist, side, ask, now):
    """True if this side's ask fell by more than HM_MAX_DROP over the look-back. A safety check:
    in the data it made no measurable difference."""
    if not hist or config.HM_MAX_DROP <= 0:
        return False
    old = None
    for t, s, a in hist:
        if now - t >= config.HM_DROP_LOOKBACK_S:
            old = (s, a)
        else:
            break
    if not old or old[0] != side:
        return False
    return old[1] - ask > config.HM_MAX_DROP + 1e-9


class _HourVault:
    """Stands in for the vault while one strike settles, so the real vault can lock the hour's
    net profit once every strike of that hour has settled."""
    def __init__(self, real):
        self.real = real

    def lock(self, pnl):
        return 0.0

    @property
    def locked(self):
        return self.real.locked


class HourlyMulti:
    MODE = MODE_NAME                 # subclasses (bot/hourly_pro.py) keep their own account, state file and label
    STATE_KEY = "HM_STATE_FILE"
    BALANCE_KEY = "HM_PAPER_BALANCE"
    LABEL = "Hourly ladder (paper)"

    def __init__(self, events=None):
        self._events = events or (lambda *a, **k: None)
        self.ex = PaperExchange(self._quiet)
        self.ex.mode_name = lambda: self.MODE
        self.vault = Vault(self.MODE)
        self.ex.vault = _HourVault(self.vault)
        self.ex.balance = getattr(config, self.BALANCE_KEY)
        self.markets = {}            # ticker -> Market, for everything held or bid on
        self.closes = {}             # ticker -> close time
        self.event_of = {}           # ticker -> event ticker (the hour)
        self.hour_pnl = collections.defaultdict(float)    # event -> settled pnl so far
        self.buys = collections.Counter()                 # event -> filled buys
        self.last_buy = {}           # (event, leg) -> time of last placed bid
        self.pending = {}            # oid -> dict(ticker, side, price, placed, event, leg, base)
        self.since = {}              # (leg, ticker, side) -> first time it qualified
        self.hist = collections.defaultdict(lambda: collections.deque(maxlen=120))  # ticker -> (t, side, ask)
        self.seen = collections.deque(maxlen=5000)
        self._seen = set()
        self.view = {"status": "starting", "hour": None, "left": None, "legs": []}
        self.last_warn = 0.0
        self._open_events, self._events_at, self._event_close = [], 0.0, {}
        self._load()

    # ---------- plumbing ----------
    def _quiet(self, kind, text, **data):
        if kind == "fill":
            self.event("fill", text)

    def event(self, kind, text):
        self._events(kind, f"{self.LABEL}: {text}")

    def _save(self):
        st = {"balance": self.ex.balance, "buys": dict(self.buys), "hour_pnl": dict(self.hour_pnl),
              "positions": {tk: {"pos": position_to_dict(p), "close": self.closes.get(tk),
                                 "event": self.event_of.get(tk)}
                            for tk, p in self.ex.positions.items()
                            if p.shares["up"] > 0 or p.shares["down"] > 0}}
        try:
            path = getattr(config, self.STATE_KEY)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(st, f)
            os.replace(tmp, path)
        except OSError:
            pass

    def _load(self):
        import csv
        try:
            with open(config.TRADE_LOG, newline="") as f:
                for r in csv.DictReader(f):
                    if r.get("mode") == self.MODE:
                        self.ex.settled.append({k: (float(v) if k in ("up", "down", "cost", "fees", "pnl", "balance")
                                                    else v) for k, v in r.items()})
        except (OSError, ValueError):
            pass
        try:
            with open(getattr(config, self.STATE_KEY)) as f:
                st = json.load(f)
        except (OSError, ValueError):
            return
        self.ex.balance = float(st.get("balance", self.ex.balance))
        self.buys.update(st.get("buys", {}))
        self.hour_pnl.update(st.get("hour_pnl", {}))
        for tk, d in (st.get("positions") or {}).items():
            self.ex.positions[tk] = position_from_dict(d["pos"])
            self.closes[tk] = d.get("close") or 0
            self.event_of[tk] = d.get("event") or tk.rsplit("-", 1)[0]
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
        await self._settle_due(client, now)
        if not config.ENABLE_HOURLY_MULTI:
            for oid in list(self.pending):
                await self._cancel(oid, "turned off")
            self.view.update(status="off", legs=[])
            return
        event, close = await self._current_event(client, now)
        if not event:
            self.view.update(status="no hourly market open", legs=[], hour=None)
            return
        ms = (await client._req("GET", "/markets", params={"event_ticker": event, "limit": 200})).get("markets", [])
        ms = [m for m in ms if m.get("status") in ("active", "open")]
        if not ms:
            return
        left = close - now
        for m in ms:
            sp = side_prices(m)
            if sp:
                self.hist[m["ticker"]].append((now, sp[0], sp[2]))
        if self.pending:
            await self._manage_pending(client, ms, now)
        held = {tk for tk, p in self.ex.positions.items() if p.shares["up"] > 0 or p.shares["down"] > 0}
        held |= {pe["ticker"] for pe in self.pending.values()}
        views = []
        room, why_room = self._room(event)
        for leg in legs():
            p, why = choose(ms, leg, left, held, self.hist, now)
            v = {"leg": leg["name"], "band": [leg["lo"], leg["hi"]], "pick": None, "why": why}
            if p:
                m, side, bid, ask = p
                key = (leg["name"], m["ticker"], side)
                self.since = {k: t for k, t in self.since.items() if k[0] != leg["name"] or k == key}
                self.since.setdefault(key, now)
                held_s = now - self.since[key]
                v["pick"] = {"strike": _label(m), "side": side, "ask": ask, "held_s": round(held_s)}
                gap_ok = now - self.last_buy.get((event, leg["name"]), 0) >= config.HM_GAP_S
                if not room:
                    v["why"] = why_room
                elif not gap_ok:
                    v["why"] = f"waiting {config.HM_GAP_S}s between buys"
                elif held_s < config.HM_CONFIRM_S:
                    v["why"] = f"holding {held_s:.0f}/{config.HM_CONFIRM_S}s"
                else:
                    if await self._place(client, fees, m, side, leg, event, now):
                        held.add(m["ticker"])
                        v["why"] = "bid placed"
                    room, why_room = self._room(event)
            else:
                self.since = {k: t for k, t in self.since.items() if k[0] != leg["name"]}
            views.append(v)
        if config.HM_LOCK_SCAN:
            await self._lock_scan(client, fees, ms, event, left, now)
        self.view = {"status": "watching" if left <= max([l["start"] for l in legs()] or [0]) else "waiting for the late minutes",
                     "hour": event, "left": round(left), "legs": views,
                     "buys_this_hour": self.buys[event], "committed": round(self._committed(event), 2)}

    def _committed(self, event):
        cost = sum(sum(p.cost.values()) for tk, p in self.ex.positions.items() if self.event_of.get(tk) == event)
        resting = sum(o["price"] * o["left"] for o in self.ex.orders.values()
                      if self.event_of.get(o["mkt"].ticker) == event)
        return cost + resting

    def _room(self, event):
        if self.buys[event] >= config.HM_MAX_BUYS:
            return False, f"hit {config.HM_MAX_BUYS} buys this hour"
        committed = self._committed(event)
        cap = config.HM_HOUR_BUDGET_PCT * (self.ex.balance + committed)
        first = config.HM_MIN_ONE and committed == 0          # small account: still allow one rung
        if committed + 0.99 > cap and not first:
            return False, "hourly budget used"
        if self.ex.balance < 0.99:
            return False, "out of paper money"
        return True, ""

    def _size(self, event, price):
        """Contracts for one buy at `price` (fee included): HM_SIZE_PCT of the tradable balance
        (vault money is never counted), cut to what's left of the hour's budget and the cash."""
        if config.HM_SIZE_PCT > 0:
            n = int(config.HM_SIZE_PCT * self.ex.balance / price + 1e-9)
        else:
            n = int(config.HM_CONTRACTS)
        if config.ONE_CONTRACT_ONLY:
            n = min(n, 1)
        committed = self._committed(event)
        left = config.HM_HOUR_BUDGET_PCT * (self.ex.balance + committed) - committed
        n = min(n, int(left / price + 1e-9))
        if n < 1 and config.HM_MIN_ONE and committed == 0:
            n = 1
        return max(0, min(n, int(self.ex.balance / price + 1e-9)))

    async def _current_event(self, client, now):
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

    # ---------- orders (paper only) ----------
    async def _place(self, client, fees, m, side, leg, event, now):
        mk = parse_market(m, fees)
        books = await client.books(mk.ticker)
        b = books[side]
        if b.best_ask is None:
            return False
        if config.HM_ENTRY == "ask":
            return await self._take(mk, b, side, leg, event, now, _label(m))
        bid = b.best_bid or (b.best_ask - mk.tick_at(b.best_ask))
        px = bid + mk.tick_at(bid) if bid + mk.tick_at(bid) < b.best_ask - 1e-9 else bid
        px = mk.floor_price(min(px, leg["hi"]))
        if not (leg["lo"] - 0.02 <= px < b.best_ask):
            return False
        n = self._size(event, px)
        if n < 1:
            return False
        self.markets[mk.ticker], self.closes[mk.ticker], self.event_of[mk.ticker] = mk, mk.close, event
        self.ex.fill_reason = f"hourly ladder ({leg['name']})"
        oid = await self.ex.place_bid(mk, side, px, n, strategy=f"ladder-{leg['name']}",
                                      reason=self.ex.fill_reason, now=now)
        self.pending[oid] = {"ticker": mk.ticker, "side": side, "price": px, "placed": now, "event": event,
                             "leg": leg["name"], "base": self.ex.pos(mk).shares[side], "n": n,
                             "lo": leg["lo"], "hi": leg["hi"], "label": _label(m)}
        self.last_buy[(event, leg["name"])] = now
        self.event("signal", f"[{leg['name']}] bid {n} {'Yes' if side == 'up' else 'No'} on {_label(m)} at "
                             f"{px * 100:.0f}¢ ({(mk.close - now) / 60:.0f} min left)")
        return True

    async def _take(self, mk, book, side, leg, event, now, label):
        """Buy at the ask (pays the spread and the taker fee), never above the leg's max price."""
        from bot.strategies import TakerOrder
        ask = book.best_ask
        if ask is None or not (leg["lo"] - 1e-9 <= ask <= leg["hi"] + 1e-9):
            return False
        n = self._size(event, ask + mk.fees.per_share(ask))
        if n < 1:
            return False
        self.markets[mk.ticker], self.closes[mk.ticker], self.event_of[mk.ticker] = mk, mk.close, event
        self.ex.fill_reason = f"hourly ladder ({leg['name']})"
        got = await self.ex.buy_taker(mk, TakerOrder(f"ladder-{leg['name']}", side, float(n), leg["hi"], ask, 0.0,
                                                     self.ex.fill_reason), book)
        self.last_buy[(event, leg["name"])] = now
        if got >= 1:
            self.buys[event] += 1
            self.event("signal", f"[{leg['name']}] bought {got:g} {'Yes' if side == 'up' else 'No'} on {label} "
                                 f"at the ask, {ask * 100:.0f}¢ ({(mk.close - now) / 60:.0f} min left)")
            self._save()
        return got >= 1

    async def _manage_pending(self, client, ms, now):
        by_ticker = {m["ticker"]: m for m in ms}
        for oid, pe in list(self.pending.items()):
            try:
                trades = await client.trades_since(pe["ticker"], pe["placed"] - 2)
            except Exception:
                trades = []
            for t in reversed(trades):
                tid = t.get("trade_id")
                if tid in self._seen:
                    continue
                self._seen.add(tid)
                self.seen.append(tid)
                if len(self._seen) > 6000:
                    self._seen = set(self.seen)
                self.ex.on_trade(t)
            m = by_ticker.get(pe["ticker"])
            sp = side_prices(m) if m else None
            if sp and sp[0] == pe["side"] and sp[2] <= pe["price"] + 1e-9 and oid in self.ex.orders:
                self.ex.cross_fill(oid, types.SimpleNamespace(best_ask=sp[2], ask_levels=lambda a=sp[2]: [(a, 1e9)]))
            mk = self.markets[pe["ticker"]]
            got = self.ex.pos(mk).shares[pe["side"]] - pe["base"]
            gone = oid not in self.ex.orders
            if gone and got >= 1:
                self.buys[pe["event"]] += 1
                self.pending.pop(oid, None)
                continue
            if gone:
                self.pending.pop(oid, None)
                continue
            if now - pe["placed"] >= config.HM_WAIT_S or mk.close - now < config.HM_END_S:
                if got >= 1:
                    self.buys[pe["event"]] += 1
                await self._cancel(oid, "not filled in time" if got < 1 else "partly filled")
                if got < 1 and config.HM_ENTRY == "bid_then_ask" and mk.close - now >= config.HM_END_S:
                    try:
                        book = (await client.books(pe["ticker"]))[pe["side"]]
                    except Exception:
                        continue
                    leg = {"name": pe["leg"], "lo": pe["lo"], "hi": pe["hi"]}
                    await self._take(mk, book, pe["side"], leg, pe["event"], now, pe.get("label", pe["ticker"]))
        self._save()

    async def _cancel(self, oid, why):
        pe = self.pending.pop(oid, None)
        if oid in self.ex.orders:
            await self.ex.cancel(oid)
        if pe and why not in ("filled",):
            self.event("info", f"[{pe['leg']}] bid at {pe['price'] * 100:.0f}¢ canceled ({why})")

    async def _lock_scan(self, client, fees, ms, event, left, now):
        """Yes on a lower strike + No on a higher strike pays at least $1 whatever BTC does. If both
        asks plus fees cost under $1 - HM_LOCK_MIN_EDGE, take both (paper). Never seen in the data;
        kept to measure how often it shows up live."""
        rows = []
        for m in ms:
            k, yb, ya = _f(m.get("floor_strike")), _f(m.get("yes_bid_dollars")), _f(m.get("yes_ask_dollars"))
            if k is not None and yb and ya and 0 < ya < 1:
                rows.append((k, m, yb, ya))
        rows.sort(key=lambda r: r[0])
        for i, (k1, m1, _, ya1) in enumerate(rows):
            for k2, m2, yb2, _ in rows[i + 1:]:
                no_ask2 = round(1 - yb2, 4)
                cost = ya1 + no_ask2 + fees.per_share(ya1) + fees.per_share(no_ask2)
                if cost < 1 - config.HM_LOCK_MIN_EDGE:
                    self.event("signal", f"lock found: Yes {_label(m1)} at {ya1 * 100:.0f}¢ + No {_label(m2)} "
                                         f"at {no_ask2 * 100:.0f}¢ = {cost * 100:.1f}¢ with fees")
                    await self._take_lock(client, fees, m1, m2, event)
                    return

    async def _take_lock(self, client, fees, m1, m2, event):
        from bot.strategies import TakerOrder
        n = 1 if config.ONE_CONTRACT_ONLY else max(1, int(config.HM_CONTRACTS))
        for m, side in ((m1, "up"), (m2, "down")):
            mk = parse_market(m, fees)
            self.markets[mk.ticker], self.closes[mk.ticker], self.event_of[mk.ticker] = mk, mk.close, event
            book = (await client.books(mk.ticker))[side]
            if book.best_ask is None:
                return
            self.ex.fill_reason = "hourly ladder (lock)"
            await self.ex.buy_taker(mk, TakerOrder("ladder-lock", side, float(n), book.best_ask, book.best_ask,
                                                    0.0, "cross-strike lock"), book)
        self._save()

    # ---------- settlement ----------
    async def _settle_due(self, client, now):
        done_events = set()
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
                ev = self.event_of.get(tk, tk.rsplit("-", 1)[0])
                self.hour_pnl[ev] += pnl
                done_events.add(ev)
                self.event("settle", f"{_label_tk(tk)} settled {'Yes' if winner == 'up' else 'No'}: "
                                     f"{'+' if pnl >= 0 else '-'}${abs(pnl):.2f}")
        for ev in done_events:
            still_open = any(self.event_of.get(tk) == ev and (p.shares["up"] > 0 or p.shares["down"] > 0)
                             for tk, p in self.ex.positions.items())
            if still_open:
                continue
            net = self.hour_pnl.pop(ev, 0.0)
            locked = self.vault.lock(net)
            self.ex.balance -= locked
            self.event("settle", f"hour {ev} done: {'+' if net >= 0 else '-'}${abs(net):.2f} over "
                                 f"{self.buys.get(ev, 0)} buys" + (f", ${locked:.2f} to the vault" if locked else ""))
        if done_events:
            self._save()

    # ---------- dashboard ----------
    def open_bets(self):
        """Paper-only ladder buys, for the CURRENT BET card."""
        from bot.openbets import bet_row
        rows = []
        for tk, pos in self.ex.positions.items():
            r = bet_row("Ladder 1hr", False, tk, pos, _label_tk(tk), None, self.closes.get(tk))
            if r:
                rows.append(r)
        return rows

    def state(self):
        rows = list(self.ex.settled)
        by_hour = collections.defaultdict(float)
        for r in rows:
            by_hour[r["ticker"].rsplit("-", 1)[0]] += r["pnl"]
        cost = sum(r["cost"] for r in rows)
        contracts = sum(max(r["up"], r["down"]) for r in rows)
        return {**self.view, "enabled": config.ENABLE_HOURLY_MULTI, "balance": round(self.ex.balance, 2),
                "start": config.HM_PAPER_BALANCE, "vault": round(self.vault.locked, 2),
                "buys": len(rows), "wins": sum(1 for r in rows if r["pnl"] > 0),
                "hours": len(by_hour), "winning_hours": sum(1 for v in by_hour.values() if v > 0),
                "pnl": round(sum(r["pnl"] for r in rows), 2),
                "avg_price": round(cost / contracts, 3) if contracts else None,
                "per_contract": round(sum(r["pnl"] for r in rows) / contracts, 4) if contracts else None,
                "open": sum(1 for p in self.ex.positions.values() if p.shares["up"] > 0 or p.shares["down"] > 0),
                "recent": rows[-12:][::-1]}


def _ts(s):
    from datetime import datetime
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


def _label(m):
    if not m:
        return "–"
    k = _f(m.get("floor_strike"))
    return f"above ${math.ceil(k):,.0f}" if k else m.get("ticker", "")


def _label_tk(tk):
    tail = tk.rsplit("-", 1)[-1]
    k = _f(tail[1:]) if tail[:1] in ("T", "B") else None
    return f"above ${math.ceil(k):,.0f}" if k else tk
