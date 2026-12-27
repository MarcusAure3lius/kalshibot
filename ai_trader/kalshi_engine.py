"""Trading on Kalshi's hourly "BTC above $X" ladder instead of spot Bitcoin.

One contract, held to settlement by default; sold back early only if the spot price crosses
the AI's own stop or target level first. Paper mode uses Kalshi's real public order book (no
key needed) and a locally tracked cash balance; real money places plain IOC orders through
kalshi_client and reads the account's own balance.
"""
import logging
import threading
import time
import uuid

import risk_engine
from execution_engine import notify
from kalshi_client import KalshiError, iso_ts

log = logging.getLogger("trader")


class KalshiExecutionEngine:
    native_target = True   # kept for symmetry with the spot broker; unused here

    def __init__(self, cfg, store, client, data, stop_event=None, sleep=time.sleep):
        self.cfg, self.store, self.client, self.data = cfg, store, client, data
        self.stopping, self.sleep = stop_event or threading.Event(), sleep
        self.pos = store.position()
        self.min_amount = self.min_cost = 0.0

    def min_size(self, price=None):
        return 0.0

    def alert(self, text):
        self.store.put("last_event", {"t": time.time(), "text": text})
        notify(self.cfg, text)

    def _save(self):
        if self.pos:
            self.store.save_position(self.pos)

    # ---- the current best contract to trade ----
    def quote(self):
        """The soonest-closing open hourly event's near-the-money market, with its book. None
        if nothing is open right now (Kalshi's hourly ladder is briefly closed between hours)."""
        try:
            events = self.client.open_hourly_events()
        except KalshiError as e:
            log.warning("could not list Kalshi events: %s", e)
            return None
        now = time.time()
        best = None
        for ev in events:
            try:
                ms = self.client.markets(ev["event_ticker"])
            except KalshiError:
                continue
            if not ms:
                continue
            close = iso_ts(ms[0]["close_time"])
            if now < close <= now + 3600 + 30 and (best is None or close < best[0]):
                best = (close, ev["event_ticker"], ms)
        if not best:
            return None
        close, event, markets = best
        bid, ask = self.data.ticker()
        mid = (bid + ask) / 2

        def strike(m):
            s = m.get("floor_strike")
            return float(s) if s not in (None, "") else None

        cands = sorted(((abs(strike(m) - mid), m) for m in markets if strike(m) is not None), key=lambda x: x[0])
        if not cands:
            return None
        m = cands[0][1]
        try:
            book = self.client.orderbook(m["ticker"])
        except KalshiError as e:
            log.warning("could not read %s's order book: %s", m["ticker"], e)
            return None
        return {"ticker": m["ticker"], "event": event, "strike": strike(m), "close_time": close, "book": book}

    # ---- entry ----
    def _cash(self):
        return self.store.get("kalshi_cash", self.cfg.paper_start)

    def _spend(self, amount):
        self.store.put("kalshi_cash", self._cash() - amount)

    def _fill(self, ticker, side, price, count):
        """One IOC attempt. Returns (filled_count, average_price)."""
        if count <= 0:
            return 0, 0.0
        if self.cfg.paper:
            book = self.client.orderbook(ticker)
            best = book.get(f"{side}_ask")
            crosses = best is not None and price >= best
            return (count, best) if crosses else (0, 0.0)
        try:
            r = self.client.place(ticker, side, price, count, tif="immediate_or_cancel")
        except KalshiError as e:
            log.error("Kalshi order failed: %s", e)
            return 0, 0.0
        got = float(r.get("fill_count") or 0)
        if got <= 0:
            return 0, 0.0
        avg_yes = r.get("average_fill_price")
        price = (float(avg_yes) if side == "yes" else 1 - float(avg_yes)) if avg_yes not in (None, "") else price
        return got, price

    def open_trade(self, plan, market):
        """One patient attempt at the current bid, then (if allowed) one taker attempt at the ask."""
        ticker = market["ticker"]
        bid0, ask0 = self.data.ticker()
        self.pos = {"id": uuid.uuid4().hex[:10], "status": "entering", "side": plan.side, "ticker": ticker,
                   "event": market["event"], "strike": market["strike"], "close_time": market["close_time"],
                   "opened": time.time(), "closed": None, "count": 0, "entry": 0.0,
                   "entry_spot": round((bid0 + ask0) / 2, 2), "stop": plan.stop_price,
                   "target": plan.target_price, "fees": 0.0, "pnl": None, "how": ""}
        self._save()
        book = market["book"]
        bid, ask = book.get(f"{plan.side}_bid"), book.get(f"{plan.side}_ask")
        filled, cost = 0, 0.0
        try:
            if bid is not None and plan.count > 0:
                n, p = self._fill(ticker, plan.side, bid, plan.count)
                filled, cost = n, n * p
            if filled < plan.count and self.cfg.entry_fallback == "taker" and ask is not None:
                n2, p2 = self._fill(ticker, plan.side, ask, plan.count - filled)
                filled, cost = filled + n2, cost + n2 * p2
        except KalshiError as e:
            self.store.drop_position(self.pos["id"])
            self.pos = None
            return f"Not traded: Kalshi error ({e})."
        if not filled:
            self.store.drop_position(self.pos["id"])
            self.pos = None
            return "Not traded: no fill."
        price = cost / filled
        fee = risk_engine.kalshi_fee(filled, price)
        if self.cfg.paper:
            self._spend(filled * price + fee)
        self.pos.update(status="open", count=filled, entry=round(price, 4), fees=fee)
        self._save()
        side_word = "Yes" if plan.side == "yes" else "No"
        self.alert(f"Bought {filled} {side_word} on {ticker} at {price:.0%}. Stop {self.pos['stop']:,.0f}, "
                  f"target {self.pos['target']:,.0f} (BTC).")
        return f"Bought {filled} {side_word} contract(s) on {ticker} at {price:.0%}."

    # ---- managing an open contract ----
    def _close_at_best(self, how):
        """Sell the position back right now, at whatever the book will give (or mark it won/lost
        if the market has already settled)."""
        p = self.pos
        try:
            result, _ = self.client.result(p["ticker"]) if not self.cfg.paper else (None, None)
        except KalshiError:
            result = None
        if result is not None or (self.cfg.paper and time.time() >= p["close_time"] + 5):
            won = self._settled_won(p, result)
            payout = p["count"] * (1.0 if won else 0.0)
            if self.cfg.paper:
                self._spend(-payout)
            self._finish(payout - p["entry"] * p["count"], "won at settlement" if won else "lost at settlement")
            return
        try:
            book = self.client.orderbook(p["ticker"])
        except KalshiError as e:
            log.warning("could not read the book to exit %s: %s", p["ticker"], e)
            return
        side = p["side"]
        bid = book.get(f"{side}_bid")
        if bid is None:
            return                                    # nothing to sell into right now; try again next look
        if not self.cfg.paper:
            try:
                r = self.client.close(p["ticker"], side, bid, p["count"], tif="immediate_or_cancel")
            except KalshiError as e:
                log.error("could not close %s: %s", p["ticker"], e)
                return
            got = int(r.get("fill_count") or 0)
            if got <= 0:
                return                                 # nothing closed; try again next look
            if got < p["count"]:
                self.alert(f"Only {got} of {p['count']} contracts closed on {p['ticker']}; "
                          f"treating the position as closed at that size.")
                p["count"] = got
        proceeds = p["count"] * bid
        fee = risk_engine.kalshi_fee(p["count"], bid)
        if self.cfg.paper:
            self._spend(fee - proceeds)
        self._finish(proceeds - fee - p["entry"] * p["count"], how)

    def _settled_won(self, p, result):
        """Live: Kalshi's own result. Paper: approximate from the current spot price, since the
        bot has no access to Kalshi's official settlement index."""
        if result is not None:
            return (result == "up") == (p["side"] == "yes")
        bid, ask = self.data.ticker()
        above = (bid + ask) / 2 >= p["strike"]
        return above == (p["side"] == "yes")

    def _finish(self, pnl, how):
        p = self.pos
        p.update(status="closed", closed=time.time(), pnl=round(pnl, 4), how=how)
        self._save()
        self.pos = None
        self.alert(f"Closed: {how}. Result {pnl:+,.2f} after fees.")

    def manage(self):
        p = self.pos
        if not p:
            return
        if p["status"] == "entering":
            # An entry only ever either fully resolves within open_trade or is dropped; if the
            # bot was restarted mid-entry, there is nothing to recover (no resting orders are
            # ever left open on Kalshi by this bot), so just give up on it.
            if time.time() - p["opened"] > 60:
                self.store.drop_position(p["id"])
                self.pos = None
            return
        now = time.time()
        bid, ask = self.data.ticker()
        price = (bid + ask) / 2
        sign = 1 if p["side"] == "yes" else -1
        if (price - p["stop"]) * sign <= 0:
            return self._close_at_best("stop: the view was invalidated")
        if (price - p["target"]) * sign >= 0:
            return self._close_at_best("target reached early")
        if now >= p["close_time"]:
            return self._close_at_best("held to settlement")

    def reconcile(self):
        """Returns a reason not to trade, or None."""
        self.manage()
        return "A Kalshi contract is already open." if self.pos else None

    # ---- equity (used by Bot.check_equity, which expects a "broker") ----
    def equity(self, price=None):
        base = self._cash() if self.cfg.paper else self._live_balance()
        p = self.pos
        if p and p["status"] in ("open", "entering") and p["count"]:
            mark = p["entry"]
            try:
                book = self.client.orderbook(p["ticker"])
                side_bid = book.get(f"{p['side']}_bid")
                if side_bid is not None:
                    mark = side_bid
            except KalshiError:
                pass
            base += p["count"] * mark
        return base

    def _live_balance(self):
        try:
            return self.client.balance()
        except KalshiError as e:
            log.warning("could not read the Kalshi balance: %s", e)
            return self._cash()

    def held(self):
        return 0.0
