"""Order execution.
PaperExchange: simulated money, fills simulated against Kalshi's real book and real trades.
KalshiExchange: real orders on Kalshi's demo or live exchange."""
import csv
import dataclasses
import itertools
import math
import os
import time
from collections import defaultdict

import config
from bot.vault import Vault
from bot.kalshi import (KalshiError, fill_count, fill_price, fill_side, fnum, friendly,
                        is_ours, new_client_id)


def entry_cap(strategy):
    """Highest price an entry may fill at, or None when this order is an exit/hedge or the cap is off."""
    cap = float(getattr(config, "MAX_BUY_PRICE", 0) or 0)
    if cap <= 0 or strategy.startswith("exit") or strategy == "ladder-lock":
        return None
    return cap


def _capped(order):
    """Entry takers may still fill below the cap, never at or above it; None if the cheapest level is already there."""
    cap = entry_cap(order.strategy)
    if cap is None or order.limit < cap - 1e-9:
        return order
    top = round(cap - 0.01, 4)
    if top <= 0:
        return None
    return dataclasses.replace(order, limit=top)


class Position:
    def __init__(self):
        self.shares = {"up": 0.0, "down": 0.0}
        self.cost = {"up": 0.0, "down": 0.0}
        self.fees = 0.0
        self.by_strategy = defaultdict(float)
        self.side_strategy = defaultdict(float)     # (strategy, side) -> contracts
        self.fills = 0


def position_to_dict(p):
    return {"shares": p.shares, "cost": p.cost, "fees": p.fees, "fills": p.fills,
            "by_strategy": dict(p.by_strategy),
            "side_strategy": {f"{k[0]}|{k[1]}": v for k, v in p.side_strategy.items()}}


def position_from_dict(d):
    p = Position()
    p.shares = {k: float(v) for k, v in d.get("shares", {}).items()}
    p.cost = {k: float(v) for k, v in d.get("cost", {}).items()}
    p.fees = float(d.get("fees", 0))
    p.fills = int(d.get("fills", 0))
    p.by_strategy.update(d.get("by_strategy", {}))
    for k, v in d.get("side_strategy", {}).items():
        strat, _, side = k.rpartition("|")
        p.side_strategy[(strat, side)] = v
    return p


class PaperExchange:
    live = False

    def __init__(self, events):
        self.events = events                  # callable(kind, text, **data)
        self.balance = config.PAPER_START_BALANCE
        self.positions = {}
        self.orders = {}                      # id -> dict(mkt, side, price, left, placed)
        self._ids = itertools.count(1)
        self.settled = []                     # rows for the dashboard
        self.on_fill = None                   # journal hook, set by the engine
        self.fill_reason = ""
        self.vault = Vault("paper")           # locked profits: never part of self.balance

    async def start(self):
        pass

    def pos(self, mkt):
        return self.positions.setdefault(mkt.ticker, Position())

    def window_spend(self, mkt):
        p = self.positions.get(mkt.ticker)
        resting = sum(o["price"] * o["left"] for o in self.orders.values()        # exit bids only close positions,
                      if o["mkt"].ticker == mkt.ticker and not o.get("strategy", "").startswith("exit"))   # so they don't use budget
        return (sum(p.cost.values()) if p else 0.0) + resting

    def _record_fill(self, mkt, side, shares, price, strategy, taker, fee=None):
        if fee is None:
            fee = mkt.fees.taker_fee(shares, price) if taker else mkt.fees.maker_fee(shares, price)
        cost = shares * price + fee
        p = self.pos(mkt)
        p.shares[side] += shares
        p.cost[side] += cost
        p.fees += fee
        p.by_strategy[strategy] += cost
        p.side_strategy[(strategy, side)] += shares
        p.fills += 1
        self.balance -= cost
        if self.on_fill:
            self.on_fill({"ticker": mkt.ticker, "strategy": strategy, "side": side, "shares": shares,
                          "price": price, "fee": round(fee, 4), "taker": taker, "reason": self.fill_reason})
        self.events("fill", f"{'Took' if taker else 'Filled'} {shares:g} {side.title()} at "
                            f"{price * 100:.1f}¢ ({strategy})", side=side, price=price,
                    shares=shares, strategy=strategy, fee=fee)

    # ---------- taker ----------
    async def buy_taker(self, mkt, order, book):
        order = _capped(order)
        if order is None:
            return 0
        left = order.shares
        for price, size in book.ask_levels():
            if price > order.limit + 1e-9 or left <= 0:
                break
            take = min(size, left)
            self._record_fill(mkt, order.side, take, price, order.strategy, taker=True)
            book.asks[price] = size - take
            if book.asks[price] <= 1e-9:
                del book.asks[price]
            left -= take
        return order.shares - left

    # ---------- maker ----------
    async def place_bid(self, mkt, side, price, shares, strategy="maker", reason="maker bid", ttl=None, now=None):
        """`now` is the engine's clock, so backtests replaying old data can fill bids from old trades."""
        cap = entry_cap(strategy)
        if cap is not None and price >= cap - 1e-9:
            return None
        oid = next(self._ids)
        self.orders[oid] = dict(mkt=mkt, side=side, price=price, left=shares,
                                placed=now if now is not None else time.time(),
                                strategy=strategy, reason=reason)
        return oid

    async def cancel(self, oid):
        self.orders.pop(oid, None)

    async def cancel_market(self, mkt):
        for oid in [k for k, o in self.orders.items() if o["mkt"].ticker == mkt.ticker]:
            await self.cancel(oid)

    def on_trade(self, t):
        """A Kalshi print. taker_side 'no' hit YES bids at yes_price; 'yes' hit NO bids at no_price."""
        side = "up" if t.get("taker_side") == "no" else "down"
        price = float(t["yes_price_dollars"] if side == "up" else t["no_price_dollars"])
        size = float(t.get("count_fp") or t.get("count") or 0)
        when = _iso_ts(t.get("created_time"))
        for oid, o in list(self.orders.items()):
            if o["mkt"].ticker != t.get("ticker") or o["side"] != side or when < o["placed"]:
                continue
            if price > o["price"] + 1e-9 or size <= 0:
                continue
            avail = size if price < o["price"] - 1e-9 else size * config.PAPER_QUEUE_FACTOR
            # Live orders fill in whole contracts, so paper does too: small prints add up until
            # there's at least one full contract's worth.
            o["credit"] = o.get("credit", 0.0) + avail
            fill = math.floor(min(o["left"], o["credit"]) + 1e-9)
            if fill < 1:
                continue
            o["credit"] -= fill
            self.fill_reason = o.get("reason", "maker bid")
            self._record_fill(o["mkt"], side, fill, o["price"], o.get("strategy", "maker"), taker=False)
            o["left"] -= fill
            size -= fill
            if o["left"] <= 1e-9:
                del self.orders[oid]

    def cross_fill(self, oid, book):
        """Paper only: if the ask has dropped to or below a resting bid, a real bid would have
        traded there, so fill it at the bid (as a maker)."""
        o = self.orders.get(oid)
        if not o or book.best_ask is None or book.best_ask > o["price"] + 1e-9:
            return 0
        n = math.floor(min(o["left"], sum(q for p, q in book.ask_levels() if p <= o["price"] + 1e-9)) + 1e-9)
        if n < 1:
            return 0
        self.fill_reason = o.get("reason", "")
        self._record_fill(o["mkt"], o["side"], n, o["price"], o.get("strategy", "maker"), taker=False)
        o["left"] -= n
        if o["left"] <= 1e-9:
            del self.orders[oid]
        return n

    async def sync(self):
        pass

    async def cancel_all(self):
        self.orders.clear()
        return 0

    def live_status(self):
        return None

    # ---------- settlement ----------
    async def settle(self, mkt, winner, official=None):
        await self.cancel_market(mkt)
        p = self.positions.pop(mkt.ticker, None)
        if not p or (p.shares["up"] == 0 and p.shares["down"] == 0):
            return None
        payout = p.shares[winner]
        self.balance += payout
        pnl = payout - sum(p.cost.values())
        locked = self.vault.lock(pnl)                 # half of any profit is set aside for good
        self.balance -= locked
        if locked:
            self.events("vault", f"Locked ${locked:.2f} of the ${pnl:.2f} profit. Saved so far: ${self.vault.locked:.2f}")
        row = dict(time=int(time.time()), ticker=mkt.ticker, winner=winner,
                   up=round(p.shares["up"], 2), down=round(p.shares["down"], 2),
                   cost=round(sum(p.cost.values()), 2), fees=round(p.fees, 3),
                   paired=round(min(p.shares["up"], p.shares["down"]), 2),
                   payout=round(payout, 2), pnl=round(pnl, 2), balance=round(self.balance, 2),
                   strategies=";".join(f"{k}={v:.2f}" for k, v in p.by_strategy.items()),
                   mode=self.mode_name(), locked=round(locked, 2), vault=round(self.vault.locked, 2))
        self.settled.append(row)
        self._log(row)
        return pnl

    def mode_name(self):
        return "paper"

    def _log(self, row):
        path = config.TRADE_LOG
        try:
            fields = None
            if os.path.exists(path):
                with open(path, newline="") as f:
                    old = list(csv.DictReader(f))
                with open(path, newline="") as f:
                    fields = next(csv.reader(f), None)
                if fields and any(k not in fields for k in row):     # a new column: rewrite the file once
                    fields = fields + [k for k in row if k not in fields]
                    with open(path, "w", newline="") as f:
                        w = csv.DictWriter(f, fieldnames=fields)
                        w.writeheader()
                        w.writerows(old)
            new = not fields
            with open(path, "a", newline="") as f:
                w = csv.DictWriter(f, fieldnames=fields or list(row), extrasaction="ignore")
                if new:
                    w.writeheader()
                w.writerow(row)
        except OSError:
            pass


class KalshiExchange(PaperExchange):
    """Real orders on Kalshi (demo or live).

    Safety design:
      * Kalshi's fill history is the record of truth. Every fill is read back from
        /portfolio/fills and booked once, by fill_id, at its real price and real fee.
      * Every order carries a 'kalbot-' client ID. On start and stop the bot cancels any
        resting 'kalbot-' orders, including ones left by a crash.
      * Resting bids expire on Kalshi after QUOTE_TTL_S, so a frozen or closed bot can't leave
        quotes hanging for long.
      * All orders join a Kalshi order group with a contracts-per-15s limit. If something goes
        wrong and fills pile up, Kalshi cancels everything on its side.
      * A write whose outcome is unknown (timeout/5xx) is never resent; the bot looks it up.
    """
    live = True

    def __init__(self, events, client, on_halt):
        super().__init__(events)
        self.client = client
        self.mode_name = lambda: client.mode
        self.on_halt = on_halt
        self.session_start = int(time.time()) - 5
        self.remote = {}            # local id -> kalshi order id
        self.accounted = set()      # kalshi order ids already booked from the order response
        self.seen_fills = set()
        self.markets = {}           # ticker -> Market (for booking fills)
        self.groups = {}            # shard -> order group id
        self.kalshi = {"total": None, "shards": {}, "portfolio": None, "synced": 0.0}
        self.session_pnl = 0.0
        self.unknown_fill_tickers = set()
        self.recent = {}            # kalshi order id -> (strategy, reason) for orders we just canceled
        self.paused_until = 0.0
        self._sync_n = 0
        self.balance = 0.0
        self.vault = Vault(client.mode)

    # ---------- lifecycle ----------
    async def start(self):
        st = await self.client.exchange_status()
        if not st.get("exchange_active", True) or not st.get("trading_active", True):
            raise RuntimeError("Kalshi isn't accepting trades right now (exchange paused or closed).")
        await self.refresh_balance()
        shard_cash = self.kalshi["shards"].get(config.CRYPTO_SHARD, 0.0)
        if self.kalshi["shards"] and shard_cash < 1:
            raise RuntimeError(f"Your Kalshi crypto balance is ${shard_cash:.2f}. API orders can't use money "
                               f"from the main balance, so move funds in Settings > Account first.")
        n = await self.cancel_all()
        if n:
            self.events("info", f"Canceled {n} leftover bot order{'s' if n != 1 else ''} on Kalshi")
        await self._move_to_vault()                       # finish any move a past run couldn't
        self.events("info", f"Connected to Kalshi {config.MODE}. Crypto balance ${shard_cash:.2f}, "
                            f"bot bankroll ${self.balance:.2f}")

    async def refresh_balance(self):
        info = await self.client.balance_info()
        self.kalshi.update(info, synced=time.time())
        cash = info["shards"].get(config.CRYPTO_SHARD, info["total"]) if info["shards"] else info["total"]
        cash -= self.vault.pending                        # locked profit still waiting to be moved out
        open_cost = sum(sum(p.cost.values()) for p in self.positions.values())
        cap = config.LIVE_BANKROLL_USD + self.session_pnl - self.vault.session - open_cost
        self.balance = max(0.0, min(cash, cap))

    async def _move_to_vault(self):
        """Move locked profit from the crypto balance (which the bot trades) to the main balance
        (which API orders can't use). If it fails, it stays locked and is retried later."""
        amt = math.floor(self.vault.pending * 100 + 1e-9) / 100
        if amt < 0.01 or not self.kalshi["shards"]:
            return
        try:
            await self.client.transfer_to_shard(amt, 0, from_shard=config.CRYPTO_SHARD)
        except KalshiError as e:
            self.events("warn", f"Couldn't move ${amt:.2f} of locked profit to your main balance yet "
                                f"({friendly(e)}). It stays locked; the bot will try again.")
            return
        self.vault.moved(amt)
        self.events("vault", f"Moved ${amt:.2f} of locked profit to your main Kalshi balance, "
                             f"where the bot can't trade it. Saved so far: ${self.vault.locked:.2f}")

    async def _group(self, mkt):
        shard = mkt.exchange_index
        if shard not in self.groups:
            self.groups[shard] = await self.client.create_group(config.KILL_CONTRACTS_15S, shard)
        return self.groups[shard]

    # ---------- placing ----------
    def _handle(self, e, what):
        msg = friendly(e)
        if isinstance(e, KalshiError) and e.code == "exceeded_order_group_contracts_limit":
            self.on_halt(msg)
        elif isinstance(e, KalshiError) and e.code in ("insufficient_balance", "insufficient_shard_balance"):
            self.paused_until = time.time() + 60
            self.events("warn", f"{msg} Pausing new orders for a minute.")
        elif isinstance(e, KalshiError) and e.code in ("TRADING_BLOCKED", "permission_denied", "unauthorized") or \
                (isinstance(e, KalshiError) and e.status == 403):
            self.on_halt(msg)
        elif "post only cross" not in str(e):
            self.events("warn", f"{what} failed: {msg}")

    async def _find_by_client_id(self, mkt, cid):
        try:
            for o in await self.client.resting_orders(mkt.ticker):
                if o.get("client_order_id") == cid:
                    return o
        except KalshiError:
            pass
        return None

    async def buy_taker(self, mkt, order, book):
        if time.time() < self.paused_until:
            return 0
        order = _capped(order)
        if order is None:
            return 0
        self.markets[mkt.ticker] = mkt
        count = int(order.shares)
        if count < 1:
            return 0
        cid = new_client_id()
        try:
            r = await self.client.place(mkt, order.side, order.limit, count, "immediate_or_cancel",
                                        client_id=cid, group_id=await self._group(mkt))
        except KalshiError as e:
            if e.outcome_unknown:
                self.events("warn", "Order outcome unknown (Kalshi timed out). Any fill will be picked up from your fill history.")
            else:
                self._handle(e, "Order")
            return 0
        got = fnum(r.get("fill_count"))
        if got > 0:
            avg_yes = fnum(r.get("average_fill_price"), None)
            price = (avg_yes if order.side == "up" else 1 - avg_yes) if avg_yes is not None else order.limit
            fee = fnum(r.get("average_fee_paid")) * got if r.get("average_fee_paid") else None
            self.accounted.add(r["order_id"])
            self._record_fill(mkt, order.side, got, round(price, 4), order.strategy, taker=True, fee=fee)
        return got

    async def place_bid(self, mkt, side, price, shares, strategy="maker", reason="maker bid", ttl=None, now=None):
        if time.time() < self.paused_until:
            return None
        self.markets[mkt.ticker] = mkt
        cap = entry_cap(strategy)
        if cap is not None and price >= cap - 1e-9:
            return None
        count = int(shares)
        if count < 1 or not mkt.on_grid(price):
            return None
        cid = new_client_id()
        try:
            group = await self._group(mkt)
            r = await self.client.place(mkt, side, price, count, "good_till_canceled", post_only=True,
                                        client_id=cid, group_id=group,
                                        expiration=min(int(time.time()) + (ttl or config.QUOTE_TTL_S), mkt.close - 5))
        except KalshiError as e:
            if not e.outcome_unknown:
                self._handle(e, "Bid")
                return None
            found = await self._find_by_client_id(mkt, cid)       # did it go through?
            if not found:
                return None
            r = {"order_id": found["order_id"], "fill_count": found.get("fill_count_fp"),
                 "remaining_count": found.get("remaining_count_fp")}
        if fnum(r.get("remaining_count"), count) <= 0 and fnum(r.get("fill_count")) <= 0:
            return None
        oid = await super().place_bid(mkt, side, price, count, strategy, reason)
        self.orders[oid]["left"] = fnum(r.get("remaining_count"), count)
        self.remote[oid] = r["order_id"]
        return oid

    async def cancel(self, oid):
        rid = self.remote.pop(oid, None)
        local = self.orders.get(oid)
        if rid and local:                       # a fill can land just before the cancel: remember whose order it was
            self.recent[rid] = (local.get("strategy", "maker"), local.get("reason", ""))
            if len(self.recent) > 200:
                self.recent.pop(next(iter(self.recent)))
        if rid and local:
            try:
                await self.client.cancel(rid, local["mkt"].ticker)
            except KalshiError as e:
                if e.code != "not_found":
                    self.events("warn", f"Cancel failed, will retry on next sync: {friendly(e)}")
                    self.remote[oid] = rid
                    return
        await super().cancel(oid)

    async def cancel_all(self):
        """Cancel every resting kalbot order on Kalshi (all tickers in the series). Verified."""
        canceled = 0
        for attempt in range(3):
            try:
                resting = [o for o in await self.client.resting_orders() if is_ours(o)]
            except KalshiError as e:
                self.events("warn", f"Couldn't list open orders: {friendly(e)}")
                break
            if not resting:
                break
            failed = await self.client.cancel_many([(o["order_id"], o["ticker"]) for o in resting])
            canceled += len(resting) - len(failed)
            if not failed:
                break
        self.orders.clear()
        self.remote.clear()
        return canceled

    def on_trade(self, t):
        pass                                     # real fills come from sync()

    # ---------- reading back ----------
    async def sync(self):
        """Book new fills, drop orders that are gone, cancel orphans, refresh cash."""
        self._sync_n += 1
        try:
            fills = await self.client.fills(min_ts=self.session_start)
        except KalshiError as e:
            self.events("warn", f"Fill sync failed: {friendly(e)}")
            return
        for f in sorted(fills, key=lambda f: f.get("created_time") or ""):
            fid = f.get("fill_id") or f.get("trade_id")
            if fid in self.seen_fills:
                continue
            self.seen_fills.add(fid)
            if f.get("order_id") in self.accounted:
                continue
            mkt = self.markets.get(f.get("ticker") or f.get("market_ticker"))
            if not mkt:
                tk = f.get("ticker")
                if tk not in self.unknown_fill_tickers:
                    self.unknown_fill_tickers.add(tk)
                    self.events("warn", f"Ignoring fills on {tk}: not a market this bot traded.")
                continue
            side = fill_side(f)
            n = fnum(f.get("count_fp") or f.get("count"))
            local = next((k for k, v in self.remote.items() if v == f.get("order_id")), None)
            strategy = "maker" if not f.get("is_taker") else "taker"
            if local in self.orders:
                strategy = self.orders[local].get("strategy", strategy)
                self.fill_reason = self.orders[local].get("reason", "")
            elif f.get("order_id") in self.recent:              # filled right before we canceled it
                strategy, self.fill_reason = self.recent[f.get("order_id")]
            self._record_fill(mkt, side, n, round(fill_price(f, side), 4), strategy,
                              taker=bool(f.get("is_taker")), fee=fnum(f.get("fee_cost")))
            if local in self.orders:
                self.orders[local]["left"] -= n
                if self.orders[local]["left"] <= 1e-9:
                    del self.orders[local]
                    self.remote.pop(local, None)

        if self._sync_n % 5 == 0:
            try:
                resting = {o["order_id"]: o for o in await self.client.resting_orders() if is_ours(o)}
                known = set(self.remote.values())
                for oid, rid in list(self.remote.items()):
                    if rid not in resting:                      # filled, expired or canceled
                        self.orders.pop(oid, None)
                        self.remote.pop(oid, None)
                orphans = [(r, o["ticker"]) for r, o in resting.items() if r not in known]
                if orphans:
                    await self.client.cancel_many(orphans)
                await self.refresh_balance()
            except KalshiError as e:
                self.events("warn", f"Order check failed: {friendly(e)}")

    async def settle(self, mkt, winner, official=None):
        pnl = await super().settle(mkt, winner, official)
        if pnl is not None:
            self.session_pnl += pnl
            await self._move_to_vault()
        try:
            await self.refresh_balance()
        except KalshiError:
            pass
        return pnl

    def live_status(self):
        k = self.kalshi
        return {"cash_total": k["total"], "cash_crypto": k["shards"].get(config.CRYPTO_SHARD) if k["shards"] else k["total"],
                "portfolio": k["portfolio"], "open_orders": len(self.remote), "synced": k["synced"],
                "requests": self.client.stats["requests"], "errors": self.client.stats["errors"],
                "rate_limited": self.client.stats["rate_limited"], "last_error": self.client.stats["last_error"],
                "clock_skew": round(self.client.clock_skew, 1), "bankroll": config.LIVE_BANKROLL_USD,
                "session_pnl": round(self.session_pnl, 2), "paused": time.time() < self.paused_until,
                "vault": round(self.vault.locked, 2), "vault_pending": round(self.vault.pending, 2)}

def _iso_ts(s):
    if not s:
        return time.time()
    import re
    from datetime import datetime
    s = s.replace("Z", "+00:00")
    m = re.match(r"(.*?)\.(\d+)(.*)$", s)              # Kalshi sends 1-9 fraction digits; older Pythons want 6
    if m:
        s = f"{m.group(1)}.{(m.group(2) + '000000')[:6]}{m.group(3)}"
    return datetime.fromisoformat(s).timestamp()
