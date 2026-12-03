"""Kalshi REST client (Trade API v2, V2 order endpoints), market parsing and order books.

Order model (V2): one YES book. side="bid" buys YES (= Up), side="ask" sells YES, which is
the same as buying NO (= Down) at 1 - price. All counts and prices are decimal strings.
Positions net within a market: 10 Up + 10 Down shows as 0 contracts and $10 credited to cash.
"""
import asyncio
import base64
import collections
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

import config
from bot.fees import FeeSchedule

# ---------------------------------------------------------------------------------------
# MONEY SAFETY. Every request to Kalshi goes through _req, and _req refuses anything that
# isn't on this list. There is no code anywhere in kalbot that can deposit, withdraw, or
# touch a bank account or card, and this guard blocks such a request even if one were added.
# ---------------------------------------------------------------------------------------
ALLOWED = [
    ("GET", r"/series/[\w-]+", "Read the BTC 15-minute series"),
    ("GET", r"/markets", "List markets"),
    ("GET", r"/markets/[\w.-]+", "Read one market"),
    ("GET", r"/markets/[\w.-]+/orderbook", "Read the order book"),
    ("GET", r"/markets/trades", "Read recent trades"),
    ("GET", r"/events", "List events (finds the current hourly ladder)"),
    ("GET", r"/exchange/status", "Check Kalshi is open"),
    ("GET", r"/portfolio/balance", "Read your balance"),
    ("GET", r"/portfolio/positions", "Read your positions"),
    ("GET", r"/portfolio/fills", "Read your fills"),
    ("GET", r"/portfolio/orders", "Read your open orders"),
    ("GET", r"/portfolio/orders/[\w-]+", "Read one order"),
    ("POST", r"/portfolio/events/orders", "Place an order (5% cap per order)"),
    ("DELETE", r"/portfolio/events/orders/[\w-]+", "Cancel an order"),
    ("DELETE", r"/portfolio/events/orders/batched", "Cancel several orders"),
    ("POST", r"/portfolio/order_groups/create", "Create the safety order group"),
    ("PUT", r"/portfolio/order_groups/[\w-]+/reset", "Reset the safety order group"),
    ("DELETE", r"/portfolio/order_groups/[\w-]+", "Remove the safety order group"),
    ("POST", r"/portfolio/intra_exchange_instance_transfer",
     "Move cash between your two Kalshi balances (only when you press MOVE FUNDS; stays inside Kalshi)"),
]
NEVER = ("deposit", "withdraw", "bank", "ach", "wire", "payment", "card", "payout", "funding", "linked")
_ALLOWED_RE = [(m, re.compile(rx + r"$")) for m, rx, _ in ALLOWED]
SAFETY = {"blocked": 0, "last_blocked": "", "calls": collections.deque(maxlen=60)}


def request_allowed(method, path):
    """(ok, reason) for a Kalshi API request."""
    bare = path.split("?")[0].lower()
    for word in NEVER:
        if word in bare:
            return False, f"'{word}' requests are never allowed"
    if not any(m == method and rx.match(bare) for m, rx in _ALLOWED_RE):
        return False, "not on kalbot's allowed list"
    return True, "ok"


def _ts(iso):
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def fnum(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- market data
@dataclass
class Market:
    ticker: str
    open: int
    close: int
    strike: float | None
    fees: FeeSchedule
    ranges: list = field(default_factory=list)   # [(start, end, step)]
    min_size: float = 1
    exchange_index: int = 0

    @property
    def slug(self):
        return self.ticker

    @property
    def start(self):
        return self.open

    @property
    def end(self):
        return self.close

    def tick_at(self, price):
        for lo, hi, step in self.ranges:
            if lo - 1e-9 <= price < hi + 1e-9:
                return step
        return 0.01

    @property
    def tick(self):
        return 0.01

    def floor_price(self, price):
        step = self.tick_at(price)
        return round(int(price / step + 1e-9) * step, 4)

    def on_grid(self, price):
        step = self.tick_at(price)
        return abs(price / step - round(price / step)) < 1e-6 and 0 < price < 1


def parse_market(m, fees):
    ranges = [(float(r["start"]), float(r["end"]), float(r["step"])) for r in m.get("price_ranges", [])]
    strike = m.get("floor_strike")
    return Market(ticker=m["ticker"], open=_ts(m["open_time"]), close=_ts(m["close_time"]),
                  strike=float(strike) if strike not in (None, "") else None, fees=fees,
                  ranges=ranges or [(0, 1, 0.01)], exchange_index=int(m.get("exchange_index") or 0))


@dataclass
class OrderBook:
    bids: dict = field(default_factory=dict)
    asks: dict = field(default_factory=dict)
    updated: float = 0.0

    @property
    def best_bid(self):
        return max(self.bids) if self.bids else None

    @property
    def best_ask(self):
        return min(self.asks) if self.asks else None

    def ask_levels(self):
        return sorted(self.asks.items())

    def top(self, n=10):
        return {"b": sorted(self.bids.items(), reverse=True)[:n], "a": self.ask_levels()[:n]}


def books_from_orderbook(ob):
    """Kalshi orderbook_fp -> {'up': OrderBook, 'down': OrderBook}."""
    ob = ob.get("orderbook_fp") or ob.get("orderbook") or {}
    yes = {round(float(p), 4): float(s) for p, s in (ob.get("yes_dollars") or [])}
    no = {round(float(p), 4): float(s) for p, s in (ob.get("no_dollars") or [])}
    now = time.time()
    up = OrderBook(bids=yes, asks={round(1 - p, 4): s for p, s in no.items()}, updated=now)
    down = OrderBook(bids=no, asks={round(1 - p, 4): s for p, s in yes.items()}, updated=now)
    return {"up": up, "down": down}


# ---------------------------------------------------------------- errors / limits
AUTH_CODES = {"token_authentication_failure", "authentication_error", "unauthorized"}


class KalshiError(Exception):
    def __init__(self, status, code, message="", details=""):
        if code in AUTH_CODES or status == 401:
            code = "unauthorized"
        self.status, self.code, self.details = status, code, details
        super().__init__(f"{code}{': ' + details if details else ''} (HTTP {status})")

    @property
    def outcome_unknown(self):
        """408/5xx/timeouts: the exchange may or may not have acted. Never blindly retry a write."""
        return self.status in (408, 500, 502, 503, 504) or self.code in ("timeout", "network")


FRIENDLY = {
    "insufficient_balance": "Not enough cash on Kalshi's crypto shard for this order.",
    "insufficient_shard_balance": "Your Kalshi account has no money on the crypto shard yet. Use 'Move funds' in Settings.",
    "post_only_cross": "Bid would have crossed the book, skipped.",
    "market_inactive": "This market isn't open for trading right now.",
    "trading_is_paused": "Kalshi has paused trading.",
    "exchange_is_paused": "Kalshi's exchange is paused.",
    "TRADING_BLOCKED": "Kalshi says this account isn't allowed to trade this market. Contact Kalshi support.",
    "permission_denied": "This API key doesn't have trading permission.",
    "too_many_open_orders": "Too many open orders on Kalshi.",
    "exceeded_order_group_contracts_limit": "Safety limit hit: too many contracts filled within 15 seconds. Kalshi canceled all bot orders.",
    "unauthorized": "Kalshi rejected the API key. Check the key ID, the private key, and that your computer's clock is right.",
}


def friendly(e):
    if isinstance(e, KalshiError):
        if e.code == "invalid_order" and "post only cross" in (e.details or ""):
            return FRIENDLY["post_only_cross"]
        if e.status == 403 and e.code not in FRIENDLY:
            return f"Kalshi refused the order: {e.code.replace('_', ' ')}"
        return FRIENDLY.get(e.code, str(e))
    return str(e)


class TokenBucket:
    """Client-side mirror of Kalshi's token buckets so we back off before getting 429s."""

    def __init__(self, rate, capacity):
        self.rate, self.capacity, self.tokens, self.t = rate, capacity, capacity, time.monotonic()

    async def take(self, cost):
        while True:
            now = time.monotonic()
            self.tokens = min(self.capacity, self.tokens + (now - self.t) * self.rate)
            self.t = now
            if self.tokens >= cost:
                self.tokens -= cost
                return
            await asyncio.sleep((cost - self.tokens) / self.rate)


TIERS = {"basic": (200, 100), "advanced": (300, 300), "premier": (1000, 1200)}   # read, write tokens/s
WRITE_COSTS = {"cancel": 2, "default": 10}


# ---------------------------------------------------------------- client
class KalshiClient:
    def __init__(self, session, mode, key_id="", key_path=None):
        self.session = session
        self.mode = mode
        self.base = config.api_base(mode)
        self.path_prefix = urlparse(self.base).path
        self.key_id = key_id
        self.key = None
        self.clock_skew = 0.0
        read, write = TIERS.get(config.API_TIER, TIERS["basic"])
        self.reads = TokenBucket(read, read)
        self.writes = TokenBucket(write, write)
        self.stats = {"requests": 0, "errors": 0, "rate_limited": 0, "last_error": ""}
        if mode != "paper":
            self._load_key(key_path or config.KEY_FILE)

    def _load_key(self, path):
        from cryptography.hazmat.primitives import serialization
        with open(path, "rb") as f:
            self.key = serialization.load_pem_private_key(f.read(), password=None)

    def _sign(self, method, path):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        ts = str(int((time.time() + self.clock_skew) * 1000))
        msg = (ts + method + self.path_prefix + path.split("?")[0]).encode()
        if isinstance(self.key, Ed25519PrivateKey):
            sig = self.key.sign(msg)
        else:
            sig = self.key.sign(msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                                 salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
        return {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode()}

    async def _req(self, method, path, params=None, body=None, auth=False, write=None):
        """write=None for reads, else a cost key. Reads retry; writes only retry on 429."""
        ok, why = request_allowed(method, path)
        if not ok:
            SAFETY["blocked"] += 1
            SAFETY["last_blocked"] = f"{method} {path.split('?')[0]}: {why}"
            SAFETY["calls"].appendleft({"t": time.time(), "method": method, "path": path.split("?")[0],
                                        "status": "BLOCKED", "mode": self.mode})
            raise KalshiError(0, "blocked_by_safety", f"Blocked by kalbot's money safety: {why}")
        if body and path.startswith("/portfolio/intra_exchange_instance_transfer"):
            if body.get("source") != "event_contract" or body.get("destination") != "event_contract":
                raise KalshiError(0, "blocked_by_safety", "Transfers may only move cash between Kalshi balances")
        params = {k: v for k, v in (params or {}).items() if v is not None}
        attempt = 0
        while True:
            attempt += 1
            if write:
                await self.writes.take(WRITE_COSTS.get(write, 10))
            elif auth:
                await self.reads.take(10)
            headers = self._sign(method, path) if auth else {}
            self.stats["requests"] += 1
            try:
                async with self.session.request(method, self.base + path, params=params, json=body,
                                                headers=headers) as r:
                    self._note_clock(r.headers.get("Date"))
                    data = await r.json(content_type=None) if r.content_length != 0 else {}
                    if auth:
                        SAFETY["calls"].appendleft({"t": time.time(), "method": method, "path": path.split("?")[0],
                                                    "status": r.status, "mode": self.mode})
                    if r.status < 400:
                        return data or {}
                    err = (data or {}).get("error") or data or {}
                    e = KalshiError(r.status, err.get("code") or ("unauthorized" if r.status == 401 else "http_error"),
                                    err.get("message", ""), err.get("details", ""))
            except (asyncio.TimeoutError, OSError) as ex:
                e = KalshiError(0, "timeout" if isinstance(ex, asyncio.TimeoutError) else "network", details=str(ex))
            except KalshiError as ex:
                e = ex
            self.stats["errors"] += 1
            self.stats["last_error"] = str(e)
            if e.status == 429:
                self.stats["rate_limited"] += 1
                if attempt <= 5:
                    await asyncio.sleep(min(2.0, 0.1 * 2 ** attempt))
                    continue
            elif not write and e.outcome_unknown and attempt <= 3:
                await asyncio.sleep(0.3 * attempt)
                continue
            raise e

    def _note_clock(self, date_header):
        if not date_header:
            return
        try:
            server = parsedate_to_datetime(date_header).timestamp()
            skew = server - time.time()
            if abs(skew) > 2:                       # Date has 1s resolution; only correct real drift
                self.clock_skew = skew
        except Exception:
            pass

    # ---------- public market data ----------
    async def fees(self):
        s = (await self._req("GET", f"/series/{config.SERIES}"))["series"]
        return FeeSchedule.from_series(s)

    async def current_market(self, fees, now=None):
        now = now or time.time()
        data = await self._req("GET", "/markets", params={"series_ticker": config.SERIES,
                                                          "status": "open", "limit": 10})
        for m in data.get("markets", []):
            mk = parse_market(m, fees)
            if mk.open <= now < mk.close:
                return mk
        return None

    async def market(self, ticker):
        return (await self._req("GET", f"/markets/{ticker}"))["market"]

    async def books(self, ticker):
        return books_from_orderbook(await self._req("GET", f"/markets/{ticker}/orderbook",
                                                    params={"depth": 25}))

    async def trades_since(self, ticker, min_ts, pages=1):
        out, cursor = [], None
        for _ in range(pages):
            data = await self._req("GET", "/markets/trades",
                                   params={"ticker": ticker, "min_ts": int(min_ts), "limit": 1000 if pages > 1 else 200,
                                           "cursor": cursor})
            out += data.get("trades", [])
            cursor = data.get("cursor")
            if not cursor:
                break
        return out

    async def result(self, ticker):
        m = await self.market(ticker)
        if m.get("result") in ("yes", "no"):
            ev = m.get("expiration_value")
            return ("up" if m["result"] == "yes" else "down"), (float(ev) if ev else None)
        return None, None

    async def exchange_status(self):
        return await self._req("GET", "/exchange/status")

    # ---------- account ----------
    async def balance_info(self):
        """{'total': $, 'shards': {index: $}, 'portfolio': $}"""
        d = await self._req("GET", "/portfolio/balance", auth=True)
        total = fnum(d.get("balance_dollars"), d.get("balance", 0) / 100)
        shards = {int(b.get("exchange_index", 0)): fnum(b.get("balance")) for b in d.get("balance_breakdown") or []}
        return {"total": total, "shards": shards, "portfolio": d.get("portfolio_value", 0) / 100}

    async def positions(self, ticker=None):
        d = await self._req("GET", "/portfolio/positions", params={"ticker": ticker, "limit": 100,
                                                                   "count_filter": "position"}, auth=True)
        return d.get("market_positions", [])

    async def fills(self, ticker=None, min_ts=None):
        out, cursor = [], None
        for _ in range(5):
            d = await self._req("GET", "/portfolio/fills", params={"ticker": ticker, "min_ts": min_ts,
                                                                   "limit": 200, "cursor": cursor}, auth=True)
            out += d.get("fills", [])
            cursor = d.get("cursor")
            if not cursor:
                break
        return out

    async def resting_orders(self, ticker=None):
        out, cursor = [], None
        for _ in range(5):
            d = await self._req("GET", "/portfolio/orders", params={"ticker": ticker, "status": "resting",
                                                                    "limit": 200, "cursor": cursor}, auth=True)
            out += d.get("orders", [])
            cursor = d.get("cursor")
            if not cursor:
                break
        return out

    async def order(self, order_id):
        return (await self._req("GET", f"/portfolio/orders/{order_id}", auth=True))["order"]

    # ---------- orders (V2) ----------
    @staticmethod
    def to_yes(side, price):
        """Our (up|down, price of that side) -> Kalshi (bid|ask, YES price)."""
        return ("bid", price) if side == "up" else ("ask", round(1 - price, 4))

    async def place(self, mkt, side, price, count, tif, post_only=False, client_id=None, group_id=None,
                    expiration=None):
        book_side, yes_price = self.to_yes(side, price)
        body = {"ticker": mkt.ticker, "side": book_side, "count": f"{int(count)}",
                "price": f"{yes_price:.4f}", "time_in_force": tif,
                "self_trade_prevention_type": "maker", "cancel_order_on_pause": True,
                "client_order_id": client_id or new_client_id()}
        if post_only:
            body["post_only"] = True
        if expiration and tif == "good_till_canceled":
            body["expiration_time"] = int(expiration)
        if group_id:
            body["order_group_id"] = group_id
        return await self._req("POST", "/portfolio/events/orders", body=body, auth=True, write="default")

    async def cancel(self, order_id, ticker):
        return await self._req("DELETE", f"/portfolio/events/orders/{order_id}",
                               params={"market_ticker": ticker}, auth=True, write="cancel")

    async def cancel_many(self, orders):
        """orders = [(order_id, ticker)]. Returns ids that failed."""
        failed = []
        for i in range(0, len(orders), 20):
            chunk = orders[i:i + 20]
            try:
                d = await self._req("DELETE", "/portfolio/events/orders/batched", auth=True, write="cancel",
                                    body={"orders": [{"order_id": o, "market_ticker": t} for o, t in chunk]})
                for e in d.get("orders", []):
                    if e.get("error") and (e["error"].get("code") != "not_found"):
                        failed.append(e["order_id"])
            except KalshiError:
                for o, t in chunk:                    # fall back to one at a time
                    try:
                        await self.cancel(o, t)
                    except KalshiError as e:
                        if e.code != "not_found":
                            failed.append(o)
        return failed

    async def create_group(self, contracts_limit, exchange_index):
        d = await self._req("POST", "/portfolio/order_groups/create", auth=True, write="default",
                            body={"contracts_limit": int(contracts_limit), "exchange_index": exchange_index})
        return d["order_group_id"]

    async def reset_group(self, group_id, exchange_index):
        await self._req("PUT", f"/portfolio/order_groups/{group_id}/reset", auth=True, write="default",
                        params={"exchange_index": exchange_index})

    async def delete_group(self, group_id, exchange_index):
        await self._req("DELETE", f"/portfolio/order_groups/{group_id}", auth=True, write="default",
                        params={"exchange_index": exchange_index})

    async def transfer_to_shard(self, dollars, shard, from_shard=0):
        return await self._req("POST", "/portfolio/intra_exchange_instance_transfer", auth=True, body={
            "client_transfer_id": str(uuid.uuid4()), "source": "event_contract", "destination": "event_contract",
            "amount": int(round(dollars * 10000)), "source_exchange_shard": from_shard,
            "destination_exchange_shard": shard})


_session_tag = uuid.uuid4().hex[:6]
_seq = [0]
CLIENT_PREFIX = "kalbot-"


def new_client_id():
    _seq[0] += 1
    return f"{CLIENT_PREFIX}{_session_tag}-{int(time.time())}-{_seq[0]}"


def is_ours(order):
    return (order.get("client_order_id") or "").startswith(CLIENT_PREFIX)


def fill_side(fill):
    """Which of our sides a fill bought: book_side bid = bought YES (Up), ask = sold YES (Down)."""
    bs = fill.get("book_side")
    if bs:
        return "up" if bs == "bid" else "down"
    side, action = fill.get("side"), fill.get("action")           # legacy fields
    if side == "yes":
        return "up" if action == "buy" else "down"
    return "down" if action == "buy" else "up"


def fill_price(fill, side):
    return fnum(fill.get("yes_price_dollars")) if side == "up" else fnum(fill.get("no_price_dollars"))


def fill_count(order):
    for k in ("fill_count", "fill_count_fp"):
        if order.get(k) not in (None, ""):
            return fnum(order[k])
    return 0.0
