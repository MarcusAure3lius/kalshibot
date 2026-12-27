"""Orders, stops, position tracking and the record of it all.

Store         SQLite: positions, equity, every AI decision.
PaperBroker   simulated orders against real prices.
LiveBroker    real orders through ccxt.
ExecutionEngine  the same trade logic on top of either one.
"""
import json
import logging
import sqlite3
import threading
import time
import uuid

import ccxt
import requests

import config
import risk_engine
from data_fetcher import make_exchange, retry

log = logging.getLogger("trader")
CID = "btcai"                       # every order this bot sends starts with this


class Unprotected(Exception):
    """A stop could not be placed."""


class Unknown(Exception):
    """An order was sent and we could not find out what happened to it."""


# ---------------------------------------------------------------- alerts
def notify(cfg, text):
    """Telegram and/or Discord. Never lets a failed alert disturb trading."""
    log.info("ALERT %s", text)
    jobs = []
    if cfg.telegram_token and cfg.telegram_chat:
        jobs.append((f"https://api.telegram.org/bot{cfg.telegram_token}/sendMessage",
                     {"chat_id": cfg.telegram_chat, "text": f"[{cfg.mode.upper()}] {text}"}))
    if cfg.discord_url:
        jobs.append((cfg.discord_url, {"content": f"[{cfg.mode.upper()}] {text}"[:1900]}))

    def send():
        for url, body in jobs:
            for i in range(config.RETRIES):
                try:
                    if requests.post(url, json=body, timeout=10).status_code < 300:
                        break
                except requests.RequestException:
                    pass                              # the address holds a secret, so it is not logged
                time.sleep(2 ** i)
            else:
                log.warning("An alert could not be delivered.")
    if jobs:
        threading.Thread(target=send).start()


# ---------------------------------------------------------------- storage
class Store:
    def __init__(self, path, mode):
        self.mode = mode
        self.db = sqlite3.connect(path, timeout=15, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS kv(mode TEXT, key TEXT, value TEXT, PRIMARY KEY(mode, key));
            CREATE TABLE IF NOT EXISTS positions(id TEXT PRIMARY KEY, mode TEXT, status TEXT, side TEXT,
                opened REAL, closed REAL, pnl REAL, data TEXT);
            CREATE TABLE IF NOT EXISTS orders(cid TEXT PRIMARY KEY, mode TEXT, position_id TEXT, order_id TEXT,
                kind TEXT, side TEXT, amount REAL, price REAL, sent REAL);
            CREATE TABLE IF NOT EXISTS equity(ts REAL, mode TEXT, equity REAL);
            CREATE TABLE IF NOT EXISTS decisions(ts REAL, mode TEXT, action TEXT, verdict TEXT, decision TEXT,
                snapshot TEXT, raw TEXT);
        """)
        self.db.commit()

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM kv WHERE mode=? AND key=?", (self.mode, key)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO kv VALUES(?,?,?)", (self.mode, key, json.dumps(value)))

    def save_position(self, p):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO positions VALUES(?,?,?,?,?,?,?,?)",
                            (p["id"], self.mode, p["status"], p["side"], p["opened"], p.get("closed"), p.get("pnl"),
                             json.dumps(p)))

    def position(self):
        row = self.db.execute("SELECT data FROM positions WHERE mode=? AND status IN ('entering','open')",
                              (self.mode,)).fetchone()
        return json.loads(row[0]) if row else None

    def drop_position(self, pid):
        with self.db:
            self.db.execute("DELETE FROM positions WHERE id=?", (pid,))

    def save_order(self, cid, pid, kind, side, amount, price):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO orders VALUES(?,?,?,?,?,?,?,?,?)",
                            (cid, self.mode, pid, None, kind, side, amount, price, time.time()))

    def order_id(self, cid, order_id):
        with self.db:
            self.db.execute("UPDATE orders SET order_id=? WHERE cid=?", (order_id, cid))

    def save_equity(self, equity):
        with self.db:
            self.db.execute("INSERT INTO equity VALUES(?,?,?)", (time.time(), self.mode, equity))

    def save_decision(self, decision, verdict, snapshot, raw):
        with self.db:
            self.db.execute("INSERT INTO decisions VALUES(?,?,?,?,?,?,?)",
                            (time.time(), self.mode, decision["action"], verdict, json.dumps(decision),
                             json.dumps(snapshot), raw))


# ---------------------------------------------------------------- brokers
def tidy(o):
    """The parts of a ccxt order the engine uses."""
    status = o.get("status") or "open"
    return {"id": o.get("id"), "cid": o.get("clientOrderId"), "status": status, "filled": float(o.get("filled") or 0),
            "price": float(o.get("average") or 0) or None, "amount": float(o.get("amount") or 0)}


class LiveBroker:
    """Real orders. Coinbase gets one bracket order per half (stop and target together). Kraken and Bybit get a
    stop order on the exchange, and the bot watches for the target itself."""

    def __init__(self, cfg, exchange=None):
        self.cfg = cfg
        self.ex = exchange or make_exchange(cfg.exchange, cfg.api_key, cfg.api_secret, cfg.market_type)
        self.symbol = cfg.symbol
        self.native_target = cfg.exchange == "coinbase"
        self._load()
        m = self.ex.market(self.symbol)
        self.base, self.quote = m["base"], m["quote"]
        self.min_amount = float(((m.get("limits") or {}).get("amount") or {}).get("min") or 0)
        self.min_cost = float(((m.get("limits") or {}).get("cost") or {}).get("min") or 0)

    @retry
    def _load(self):
        self.ex.load_markets()
        if self.cfg.can_short:
            try:
                self.ex.set_leverage(1, self.symbol)
            except ccxt.ExchangeError as e:
                if "not modified" not in str(e).lower():
                    raise

    @retry
    def fees(self):
        """The account's own maker and taker rates, or None."""
        try:
            f = self.ex.fetch_trading_fee(self.symbol)
            return float(f["maker"]), float(f["taker"])
        except (ccxt.NotSupported, ccxt.ExchangeError, KeyError, TypeError, ValueError):
            return None

    def round(self, amount):
        try:
            return float(self.ex.amount_to_precision(self.symbol, amount))
        except ccxt.InvalidOrder:                    # below the smallest step
            return 0.0

    def tick(self, price):
        return float(self.ex.price_to_precision(self.symbol, price))

    @retry
    def balances(self):
        b = self.ex.fetch_balance()

        def total(c):
            return float((b.get("total") or {}).get(c) or 0), float((b.get("free") or {}).get(c) or 0)
        return total(self.quote), total(self.base)

    def equity(self, price):
        (quote, _), (base, _) = self.balances()
        return quote if self.cfg.can_short else quote + base * price

    @retry
    def held(self):
        """Signed BTC the account really holds."""
        if not self.cfg.can_short:
            return self.balances()[1][0]
        total = 0.0
        for p in self.ex.fetch_positions([self.symbol]):
            n = float(p.get("contracts") or 0) * float(p.get("contractSize") or 1)
            total += n if p.get("side") == "long" else -n
        return total

    @retry
    def order(self, oid):
        if self.cfg.exchange != "bybit":
            return tidy(self.ex.fetch_order(oid, self.symbol))
        for fetch, params in ((self.ex.fetch_open_order, {}), (self.ex.fetch_open_order, {"trigger": True}),
                              (self.ex.fetch_closed_order, {}), (self.ex.fetch_closed_order, {"trigger": True})):
            try:
                return tidy(fetch(oid, self.symbol, params))
            except ccxt.OrderNotFound:
                continue
        raise ccxt.OrderNotFound(oid)

    @retry
    def open_orders(self):
        rows = self.ex.fetch_open_orders(self.symbol)
        if self.cfg.exchange == "bybit":
            rows += self.ex.fetch_open_orders(self.symbol, None, None, {"trigger": True})
        return [tidy(o) for o in rows]

    @retry
    def find(self, cid):
        """An order by our own id, open or finished."""
        for o in self.open_orders():
            if o["cid"] == cid:
                return o
        for o in self.ex.fetch_closed_orders(self.symbol, int((time.time() - 86400) * 1000), 100):
            if o.get("clientOrderId") == cid:
                return tidy(o)
        if self.cfg.exchange == "coinbase":          # Coinbase lists cancelled orders separately
            for o in self.ex.fetch_canceled_orders(self.symbol, None, 100):
                if o.get("clientOrderId") == cid:
                    return tidy(o)
        return None

    def cancel(self, oid):
        """Cancel, then report what the order finally did. A cancel can lose the race to a fill."""
        for i in range(config.RETRIES):
            try:
                if self.cfg.exchange == "bybit" and self.order(oid)["status"] == "open":
                    try:
                        self.ex.cancel_order(oid, self.symbol)
                    except ccxt.OrderNotFound:
                        self.ex.cancel_order(oid, self.symbol, {"trigger": True})
                else:
                    self.ex.cancel_order(oid, self.symbol)
            except ccxt.ExchangeError:
                pass                                 # already gone: the look below settles it
            except ccxt.NetworkError:
                pass
            o = self.order(oid)
            if o["status"] != "open":
                return o
            time.sleep(1 + i)
        raise Unknown(f"order {oid} would not cancel")

    def _submit(self, cid, kind, side, amount, price, params):
        """Send once. On a timeout, look for it before sending again with the same id."""
        params = dict(params)
        params["client_order_id" if self.cfg.exchange == "coinbase" else "clientOrderId"] = cid
        for i in range(config.RETRIES):
            try:
                o = tidy(self.ex.create_order(self.symbol, kind, side, amount, price, params))
                o["cid"] = cid
                return o
            except ccxt.NetworkError as e:
                log.warning("order %s not confirmed (%s), looking for it", cid, str(e)[:150])
                time.sleep(2 ** i)
                try:
                    found = self.find(cid)
                except ccxt.BaseError as e2:
                    raise Unknown(f"order {cid}: {str(e2)[:150]}")
                if found:
                    return found
        raise Unknown(f"order {cid} was never confirmed")

    def limit(self, cid, side, amount, price, post_only):
        return self._submit(cid, "limit", side, amount, self.tick(price),
                            {"postOnly": True} if post_only else {"timeInForce": "IOC"})

    def market(self, cid, side, amount):
        return self._submit(cid, "market", side, amount, None, {"reduceOnly": True} if self.cfg.can_short else {})

    def protect(self, cid, side, amount, stop, target):
        if self.native_target:
            size, stop, target = (self.ex.amount_to_precision(self.symbol, amount),
                                  self.ex.price_to_precision(self.symbol, stop),
                                  self.ex.price_to_precision(self.symbol, target))
            return self._submit(cid, "limit", side, amount, float(target), {"order_configuration": {
                "trigger_bracket_gtc": {"base_size": size, "limit_price": target, "stop_trigger_price": stop}}})
        params = {"stopLossPrice": self.tick(stop)}
        if self.cfg.can_short:
            params["reduceOnly"] = True
        return self._submit(cid, "market", side, amount, None, params)


class PaperBroker:
    """Simulated orders on real prices. One-minute candles are replayed, so a stop hit while the bot was off or
    between looks still counts. If one candle touches both stop and target, the stop is assumed."""
    native_target = True

    def __init__(self, cfg, store, data):
        self.cfg, self.store, self.data = cfg, store, data
        self.min_amount, self.min_cost = 0.0001, 1.0
        self.s = store.get("paper") or {"quote": cfg.paper_start, "base": 0.0, "orders": {}, "seen": time.time()}

    def _save(self):
        self.store.put("paper", self.s)

    def fees(self):
        return None

    def round(self, amount):
        return int(amount * 1e6 + 1e-6) / 1e6

    def equity(self, price):
        return self.s["quote"] + self.s["base"] * price

    def held(self):
        return self.s["base"]

    def _fill(self, o, amount, price, fee):
        sign = 1 if o["side"] == "buy" else -1
        self.s["base"] = round(self.s["base"] + sign * amount, 10)
        self.s["quote"] -= sign * amount * price + amount * price * fee
        o.update(status="closed", filled=amount, price=price)

    def _new(self, cid, side, amount, **extra):
        o = {"id": cid, "cid": cid, "status": "open", "filled": 0.0, "price": None, "amount": amount, "side": side,
             "t": time.time(), **extra}
        done = [k for k, v in self.s["orders"].items() if v["status"] != "open"]
        for k in done[:-20]:
            del self.s["orders"][k]
        self.s["orders"][cid] = o
        return o

    def limit(self, cid, side, amount, price, post_only):
        bid, ask = self.data.ticker()
        o = self._new(cid, side, amount, kind="limit", limit=price)
        best = ask if side == "buy" else bid
        crosses = price >= ask if side == "buy" else price <= bid
        if post_only and crosses:
            o["status"] = "canceled"
        elif not post_only:
            if crosses:
                self._fill(o, amount, best, self.cfg.taker_fee)
            else:
                o["status"] = "canceled"
        self._save()
        return dict(o)

    def market(self, cid, side, amount):
        bid, ask = self.data.ticker()
        o = self._new(cid, side, amount, kind="market")
        slip = 1 + config.PAPER_SLIPPAGE * (1 if side == "buy" else -1)
        self._fill(o, amount, (ask if side == "buy" else bid) * slip, self.cfg.taker_fee)
        self._save()
        return dict(o)

    def protect(self, cid, side, amount, stop, target):
        o = self._new(cid, side, amount, kind="bracket", stop=stop, target=target)
        self._save()
        return dict(o)

    def _try(self, o, open_, high, low):
        """Would this order have traded in a stretch of prices?"""
        sell = o["side"] == "sell"
        slip = 1 - config.PAPER_SLIPPAGE * (1 if sell else -1)
        if o["kind"] == "limit":
            if (high > o["limit"]) if sell else (low < o["limit"]):       # must trade through, not just touch
                self._fill(o, o["amount"], o["limit"], self.cfg.maker_fee)
        elif (low <= o["stop"]) if sell else (high >= o["stop"]):
            self._fill(o, o["amount"], (min(open_, o["stop"]) if sell else max(open_, o["stop"])) * slip, self.cfg.taker_fee)
        elif (high >= o["target"]) if sell else (low <= o["target"]):
            self._fill(o, o["amount"], o["target"], self.cfg.taker_fee)

    def sync(self):
        """Bring every open order up to date."""
        waiting = [o for o in self.s["orders"].values() if o["status"] == "open"]
        now, since = time.time(), self.s["seen"]
        if waiting:
            away = now - since
            if away > 90:                            # replay what happened while nobody was looking
                tf, sec = ("1m", 60) if away < 36000 else ("1h", 3600)
                for c in self.data.candles(tf, 700, int((since - sec) * 1000)).itertuples():
                    for o in waiting:
                        if o["status"] == "open" and c.time / 1000 >= (max(o["t"], since - 60) if sec == 60
                                                                                else max(o["t"], since) - sec):
                            self._try(o, c.open, c.high, c.low)
            bid, ask = self.data.ticker()
            for o in waiting:
                if o["status"] == "open":
                    if o["kind"] == "limit":
                        self._try(o, ask, bid, ask)  # a resting buy trades once the ask is under it
                    else:
                        px = bid if o["side"] == "sell" else ask
                        self._try(o, px, px, px)
        self.s["seen"] = now
        self._save()

    def order(self, oid):
        self.sync()
        if oid not in self.s["orders"]:
            raise ccxt.OrderNotFound(oid)
        return dict(self.s["orders"][oid])

    def open_orders(self):
        self.sync()
        return [dict(o) for o in self.s["orders"].values() if o["status"] == "open"]

    def find(self, cid):
        o = self.s["orders"].get(cid)
        return dict(o) if o else None

    def cancel(self, oid):
        o = self.order(oid)
        if o["status"] == "open":
            self.s["orders"][oid]["status"] = "canceled"
            self._save()
        return dict(self.s["orders"][oid])


# ---------------------------------------------------------------- the engine
class ExecutionEngine:
    def __init__(self, cfg, store, broker, data, stop_event=None, sleep=time.sleep):
        self.cfg, self.store, self.broker, self.data = cfg, store, broker, data
        self.stopping, self.sleep = stop_event or threading.Event(), sleep
        self.pos = store.position()

    # ---- helpers
    def alert(self, text):
        self.store.put("last_event", {"t": time.time(), "text": text})
        notify(self.cfg, text)

    def _cid(self, kind, side, amount, price):
        cid = CID + uuid.uuid4().hex[:12]
        self.store.save_order(cid, self.pos["id"] if self.pos else None, kind, side, amount, price)
        return cid

    def _save(self):
        self.store.save_position(self.pos)

    @property
    def sign(self):
        return 1 if self.pos["side"] == "long" else -1

    @property
    def exit_side(self):
        return "sell" if self.pos["side"] == "long" else "buy"

    def min_size(self, price):
        return max(self.broker.min_amount, self.broker.min_cost / price if price else 0)

    # ---- entry
    def open_trade(self, plan):
        """Patient post-only orders first, then (if allowed) one capped order at the ask. Returns a sentence."""
        side = "buy" if plan.side == "long" else "sell"
        amount = self.broker.round(plan.amount)
        if amount < self.min_size(plan.entry):
            return "Not traded: the size is below the exchange minimum."
        self.pos = {"id": uuid.uuid4().hex[:10], "side": plan.side, "status": "entering", "opened": time.time(),
                    "amount": 0.0, "entry": 0.0, "stop": plan.stop, "target": plan.target,
                    "distance": abs(plan.entry - plan.stop), "reward": abs(plan.target - plan.entry), "legs": [],
                    "fees": 0.0, "entry_orders": [], "breakeven": False}
        self._save()                                  # written down before anything is sent
        filled = cost = fees = 0.0
        problem = ""
        tries = self.cfg.entry_attempts + (self.cfg.entry_fallback == "taker")
        for i in range(tries):
            if self.stopping.is_set():
                problem = "the bot was stopped"
                break
            patient = i < self.cfg.entry_attempts
            bid, ask = self.data.ticker()
            if (ask - bid) / ((ask + bid) / 2) > self.cfg.max_spread:
                problem = "the spread widened"
                break
            best = (bid if side == "buy" else ask) if patient else \
                ask * (1 + self.cfg.max_slippage) if side == "buy" else bid * (1 - self.cfg.max_slippage)
            if abs(best - plan.entry) > (0.5 if self.cfg.style == "often" else 0.25) * abs(plan.entry - plan.stop):
                problem = "the price moved away"
                break
            if not patient and abs(plan.target - plan.entry) < self.cfg.min_reward_to_fees * 2 * self.cfg.taker_fee * best:
                problem = "buying at market would cost too much in fees"
                break
            cid = self._cid("entry", side, amount, best)
            self.pos["entry_orders"].append(cid)
            self._save()
            try:
                o = self.broker.limit(cid, side, amount, best, patient)
                self.store.order_id(cid, o["id"])
                if patient:
                    end = time.time() + self.cfg.entry_timeout
                    while time.time() < end and not self.stopping.is_set():
                        o = self.broker.order(o["id"])
                        if o["status"] != "open" or o["filled"] > 0:
                            break                     # even a part fill is protected straight away
                        self.sleep(2)
                    if o["status"] == "open":
                        o = self.broker.cancel(o["id"])
                elif o["status"] == "open" or not o["price"]:
                    o = self.broker.order(o["id"])
                    if o["status"] == "open":
                        o = self.broker.cancel(o["id"])
            except (Unknown, ccxt.NetworkError) as e:
                self.alert(f"CRITICAL: an entry order is unconfirmed ({str(e)[:150]}). Rechecking before anything else.")
                return "Entry unconfirmed; it will be checked on the next look."   # stays "entering"
            except ccxt.ExchangeError as e:
                problem = f"the exchange refused the order ({str(e)[:150]})"
                if patient and isinstance(e, ccxt.OrderImmediatelyFillable):
                    continue
                break
            if o["filled"] > 0:
                filled, px = o["filled"], o["price"] or best
                cost, fees = filled * px, filled * px * (self.cfg.maker_fee if patient else self.cfg.taker_fee)
                break
            problem = "no fill"
        if not filled:
            self.store.drop_position(self.pos["id"])
            self.pos = None
            return f"Not traded: {problem}."
        self._opened(filled, cost / filled, fees)
        return f"Opened {self.pos['side'] if self.pos else 'and closed'} {filled:.6f} BTC at {cost / filled:,.2f}."

    def _opened(self, filled, entry, fees):
        """An entry filled: work out both halves and protect them at once."""
        p = self.pos
        if not self.cfg.can_short:                    # some exchanges take the fee out of the BTC bought
            try:
                filled = min(filled, self.broker.round(self.broker.held()) or filled)
            except ccxt.BaseError as e:
                log.warning("could not check the BTC balance: %s", str(e)[:150])
        s = self.sign
        p.update(status="open", amount=filled, entry=entry, fees=fees, stop=entry - s * p["distance"],
                 target=entry + s * p["reward"])
        half = self.broker.round(filled * config.PARTIAL_SHARE)
        rest = self.broker.round(filled - half)
        first = entry + s * config.PARTIAL_AT_R * p["distance"]
        split = p["reward"] > config.PARTIAL_AT_R * p["distance"] * 1.001 and min(half, rest) >= self.min_size(entry)
        legs = [(half, first), (rest, p["target"])] if split else [(self.broker.round(filled), p["target"])]
        p["legs"] = [{"amount": a, "target": t, "stop": p["stop"], "order_id": None, "cid": None, "done": False,
                      "exits": []} for a, t in legs]
        self._save()
        self.alert(f"Opened {p['side']} {filled:.6f} BTC at {entry:,.2f}. Stop {p['stop']:,.2f}, "
                   f"target {p['target']:,.2f}.")
        self._protect_all()

    # ---- protection
    def _protect(self, leg):
        cid = self._cid("protect", self.exit_side, leg["amount"], leg["stop"])
        leg.update(cid=cid, order_id=None)
        self._save()
        o = self.broker.protect(cid, self.exit_side, leg["amount"], leg["stop"], leg["target"])
        leg["order_id"] = o["id"]
        self.store.order_id(cid, o["id"])
        self._save()

    def _protect_all(self):
        """Every unfinished part gets a stop on the exchange, or the position is closed."""
        for leg in self.pos["legs"]:
            if leg["done"] or leg["order_id"]:
                continue
            for i in range(config.RETRIES):
                try:
                    if leg["cid"]:                    # maybe an earlier attempt did arrive
                        found = self.broker.find(leg["cid"])
                        if found and (found["status"] == "open" or found["filled"] > 0):
                            leg["order_id"] = found["id"]
                            self._save()
                            break
                    self._protect(leg)
                    break
                except (Unknown, ccxt.BaseError) as e:
                    log.error("placing a stop failed: %s", str(e)[:200])
                    self.sleep(2 ** i)
            else:
                self.alert("CRITICAL: a stop could not be placed, so the position is being closed at market.")
                self.flatten("closed: no stop could be placed")
                return

    def _record_exit(self, leg, amount, price, how, fee_rate):
        leg["exits"].append({"amount": amount, "price": price, "how": how, "t": time.time()})
        self.pos["fees"] += amount * price * fee_rate
        leg["amount"] = max(0.0, round(leg["amount"] - amount, 10))
        if leg["amount"] < 1e-8 or self.broker.round(leg["amount"]) <= 0:
            leg["done"] = True
        self._save()

    def flatten(self, how):
        """Cancel the stops and close everything at market. Retried on every look until it works."""
        p = self.pos
        p["closing"] = how
        self._save()
        for leg in p["legs"]:
            if leg["done"]:
                continue
            try:
                if leg["order_id"] or leg["cid"]:
                    if not leg["order_id"]:
                        found = self.broker.find(leg["cid"])
                        leg["order_id"] = found["id"] if found else None
                    if leg["order_id"]:
                        o = self.broker.cancel(leg["order_id"])
                        leg.update(order_id=None, cid=None)
                        if o["filled"] > 0:
                            self._record_exit(leg, o["filled"], o["price"] or leg["stop"], how, self.cfg.taker_fee)
                if not leg["done"]:
                    self._market_exit(leg, how)
            except (Unknown, ccxt.BaseError) as e:
                self.alert(f"CRITICAL: couldn't close {leg['amount']:.6f} BTC ({str(e)[:150]}). Retrying; check the exchange.")
        self._finish_if_done()

    def _market_exit(self, leg, how):
        """Sell one part at market. The order's id is saved first, so a timeout can't sell it twice."""
        if leg.get("exit_cid"):
            o = self.broker.find(leg["exit_cid"])
        else:
            o = None
        if o is None:
            leg["exit_cid"] = self._cid("exit", self.exit_side, leg["amount"], None)
            self._save()
            o = self.broker.market(leg["exit_cid"], self.exit_side, leg["amount"])
        for _ in range(5):
            if o["status"] != "open" and (o["price"] or not o["filled"]):
                break
            self.sleep(1)
            o = self.broker.order(o["id"])
        if o["status"] == "open":
            raise Unknown("the closing order is still open")
        leg["exit_cid"] = None
        if o["filled"] > 0:
            bid, ask = (0, 0) if o["price"] else self.data.ticker()
            self._record_exit(leg, o["filled"], o["price"] or (bid + ask) / 2, how, self.cfg.taker_fee)
        self._save()
        if not leg["done"]:
            raise Unknown("the closing order only partly filled")

    # ---- looking after a position
    def manage(self):
        """Called every few seconds: record exits, take profits, move the stop, repair missing stops."""
        p = self.pos
        if not p:
            return
        if p["status"] == "entering":
            return self._resolve_entry()
        if p.get("closing"):
            return self.flatten(p["closing"])
        for leg in p["legs"]:
            if leg["done"] or not leg["order_id"]:
                continue
            try:
                o = self.broker.order(leg["order_id"])
            except ccxt.OrderNotFound:
                o = {"status": "canceled", "filled": 0.0, "price": None}
            if o["status"] == "open":
                continue
            leg.update(order_id=None, cid=None)
            if o["filled"] > 0:
                px = o["price"] or leg["stop"]
                won = abs(px - leg["target"]) < abs(px - leg["stop"])
                how = "target" if won else "breakeven stop" if p["breakeven"] else "stop"
                self._record_exit(leg, o["filled"], px, how, self.cfg.taker_fee)
            elif not self._still_held(leg):
                return
            self._save()
        if not self.broker.native_target:
            self._watch_targets()
        if self.pos and not p["breakeven"] and len(p["legs"]) == 2 and p["legs"][0]["done"] and not p["legs"][1]["done"] \
                and p["legs"][0]["exits"][-1]["how"] == "target":
            self._move_to_breakeven()
        if self.pos and not p.get("closing"):
            self._protect_all()
        self._finish_if_done()

    def _still_held(self, leg):
        """A stop vanished without filling. If the BTC is gone too, you closed it yourself."""
        held = self.broker.held() * self.sign
        if held >= leg["amount"] * 0.9:
            self.alert("A stop order was missing on the exchange. Putting it back.")
            return True
        bid, ask = self.data.ticker()
        for x in self.pos["legs"]:
            if not x["done"]:
                if x["order_id"]:
                    self.broker.cancel(x["order_id"])
                self._record_exit(x, x["amount"], (bid + ask) / 2, "closed outside the bot (price estimated)", 0)
                x["done"] = True
        self._finish_if_done()
        return False

    def _watch_targets(self):
        bid, ask = self.data.ticker()
        px = bid if self.pos["side"] == "long" else ask
        for leg in self.pos["legs"]:
            if leg["done"] or not leg["order_id"] or (px - leg["target"]) * self.sign < 0:
                continue
            o = self.broker.cancel(leg["order_id"])   # the BTC is tied to the stop until it is cancelled
            leg.update(order_id=None, cid=None)
            if o["filled"] > 0:
                self._record_exit(leg, o["filled"], o["price"] or leg["stop"], "stop", self.cfg.taker_fee)
            if not leg["done"]:
                leg["taking"] = True
                self._save()
        for leg in self.pos["legs"]:
            if leg.get("taking") and not leg["done"]:
                try:
                    self._market_exit(leg, "target")
                except (Unknown, ccxt.BaseError) as e:
                    log.error("taking profit failed: %s", str(e)[:200])
                    if not leg.get("exit_cid"):
                        leg["taking"] = False         # nothing outstanding: the stop goes back on below
                    else:
                        found = None
                        try:
                            found = self.broker.find(leg["exit_cid"])
                        except ccxt.BaseError:
                            pass
                        if found is None:
                            leg.update(taking=False, exit_cid=None)
                self._save()

    def _move_to_breakeven(self):
        leg = self.pos["legs"][1]
        if leg["order_id"]:
            o = self.broker.cancel(leg["order_id"])
            leg.update(order_id=None, cid=None)
            if o["filled"] > 0:
                self._record_exit(leg, o["filled"], o["price"] or leg["stop"], "stop", self.cfg.taker_fee)
        self.pos["breakeven"] = True
        leg["stop"] = self.pos["entry"]
        self._save()
        if not leg["done"]:
            self.alert(f"First half taken at {config.PARTIAL_AT_R}R. Stop on the rest moved to breakeven "
                       f"({self.pos['entry']:,.2f}).")

    def _finish_if_done(self):
        p = self.pos
        if not p or not p["legs"] or not all(x["done"] for x in p["legs"]):
            return
        for x in p["legs"]:
            if x["order_id"]:                         # nothing left for it to protect
                self.broker.cancel(x["order_id"])
                x["order_id"] = None
        exits = [e for x in p["legs"] for e in x["exits"]]
        gross = sum((e["price"] - p["entry"]) * e["amount"] for e in exits) * self.sign
        p.update(status="closed", closed=time.time(), pnl=gross - p["fees"], how=", ".join(e["how"] for e in exits))
        p.pop("closing", None)
        self._save()
        self.pos = None
        self.alert(f"Closed {p['side']}: {p['how']}. Result {p['pnl']:+,.2f} after fees.")

    # ---- reconciliation
    def _resolve_entry(self):
        """The bot stopped, or lost contact, in the middle of an entry. Find out what really happened."""
        p, filled, cost = self.pos, 0.0, 0.0
        for cid in p["entry_orders"]:
            o = self.broker.find(cid)
            if o and o["status"] == "open":
                o = self.broker.cancel(o["id"])
            if o and o["filled"] > 0:
                filled += o["filled"]
                cost += o["filled"] * (o["price"] or p["target"])
        if filled:
            return self._opened(filled, cost / filled, cost * self.cfg.taker_fee)
        if time.time() - p["opened"] > 120:           # give a slow order time to show up
            self.store.drop_position(p["id"])
            self.pos = None

    def reconcile(self):
        """Exchange first, database second. Returns a reason not to trade, or None."""
        self.manage()
        p = self.pos
        mine = {x["order_id"] for x in p["legs"]} if p else set()
        for o in self.broker.open_orders():
            if (o["cid"] or "").startswith(CID) and o["id"] not in mine and (not p or p["status"] != "entering"):
                self.alert("Cancelled a leftover order of the bot's that belonged to no position.")
                self.broker.cancel(o["id"])
        held = self.broker.held()
        bid, ask = self.data.ticker()
        price = (bid + ask) / 2
        if p:
            if p["status"] == "open" and held * self.sign < sum(x["amount"] for x in p["legs"] if not x["done"]) * 0.9:
                self.alert("The exchange holds less BTC than the bot's record. Check the account.")
            return "A BTC position is already open."
        if abs(held) >= self.min_size(price) * (5 if not self.cfg.can_short else 1):
            return "The account already holds BTC that the bot didn't buy, so it won't add to it."
        return None
