"""A small, self-contained Kalshi REST client for the AI bot.

Deliberately independent of the main bot's own Kalshi code (bot/kalshi.py) rather than
importing it: that module does `import config`, and ai_trader has its own `config` module of
the same name, so importing both in one process would make one shadow the other. Writing the
handful of calls this bot actually needs, once, here, avoids that collision entirely.

It reads the SAME saved API key id and the SAME private key file as the main bot, so going
live here needs nothing new to set up: whatever Kalshi account is already connected to the
main bot (Settings page) is what this bot trades with too.

Every write this client can make is a single plain order or a cancel of one; there is no way
to reach a deposit, withdrawal, or transfer endpoint through it.
"""
import base64
import json
import os
import re
import time
import uuid
from datetime import datetime

import requests

KALBOT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEY_FILE = os.path.join(KALBOT_ROOT, "keys", "kalshi_private_key.pem")
SETTINGS_FILE = os.path.join(KALBOT_ROOT, "settings.json")
API_BASE = os.environ.get("KALBOT_API_BASE") or "https://api.elections.kalshi.com/trade-api/v2"
PATH_PREFIX = "/trade-api/v2"
SERIES = "KXBTCD"                   # the hourly "BTC above $X" ladder the main bot already trades

ALLOWED = [
    ("GET", r"/events", "List open hourly BTC events"),
    ("GET", r"/markets", "List one event's markets"),
    ("GET", r"/markets/[\w.-]+", "Read one market (for its settlement result)"),
    ("GET", r"/markets/[\w.-]+/orderbook", "Read the order book"),
    ("GET", r"/portfolio/balance", "Read your balance"),
    ("GET", r"/portfolio/positions", "Read your positions"),
    ("GET", r"/portfolio/orders/[\w-]+", "Read one order"),
    ("POST", r"/portfolio/events/orders", "Place a plain order"),
    ("DELETE", r"/portfolio/events/orders/[\w-]+", "Cancel an order"),
]
_ALLOWED_RE = [(m, re.compile(rx + r"$")) for m, rx, _ in ALLOWED]


def _request_allowed(method, path):
    bare = path.split("?")[0]
    for word in ("deposit", "withdraw", "bank", "ach", "wire", "payment", "card", "payout", "funding", "transfer"):
        if word in bare.lower():
            return False
    return any(m == method and rx.match(bare) for m, rx in _ALLOWED_RE)


class KalshiError(Exception):
    def __init__(self, status, code, message=""):
        self.status, self.code = status, code
        self.unauthorized = code in ("unauthorized", "token_authentication_failure") or status == 401
        super().__init__(f"{code or status}{': ' + message if message else ''}")


def iso_ts(s):
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


def saved_key_id():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            return (json.load(f).get("KALSHI_KEY_ID") or "").strip()
    except (OSError, ValueError):
        return ""


def has_saved_key():
    return bool(saved_key_id()) and os.path.exists(KEY_FILE)


class KalshiClient:
    """Reads never need a key (Kalshi's market data is public). Only the account/balance and
    order calls are signed, and only when a key is available."""

    def __init__(self, key_id=None, key_path=None, base=None):
        self.key_id = key_id if key_id is not None else saved_key_id()
        self.key = None
        self.base = base or API_BASE
        path = key_path or KEY_FILE
        if self.key_id and os.path.exists(path):
            from cryptography.hazmat.primitives import serialization
            with open(path, "rb") as f:
                self.key = serialization.load_pem_private_key(f.read(), password=None)
        self.session = requests.Session()
        self.session.trust_env = True

    def _sign(self, method, path):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        ts = str(int(time.time() * 1000))
        msg = (ts + method + PATH_PREFIX + path.split("?")[0]).encode()
        if isinstance(self.key, Ed25519PrivateKey):
            sig = self.key.sign(msg)
        else:
            sig = self.key.sign(msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                                 salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
        return {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode()}

    def _req(self, method, path, params=None, body=None, auth=False, retries=3):
        if not _request_allowed(method, path):
            raise KalshiError(0, "blocked_by_safety", "not on this bot's allowed Kalshi call list")
        if auth and not self.key:
            raise KalshiError(0, "no_key", "No Kalshi API key is saved yet (set one on the main bot's Settings page).")
        params = {k: v for k, v in (params or {}).items() if v is not None}
        last = None
        for attempt in range(retries):
            headers = self._sign(method, path) if auth else {}
            try:
                r = self.session.request(method, self.base + path, params=params, json=body, headers=headers, timeout=15)
            except requests.RequestException as e:
                last = KalshiError(0, "network", str(e)[:200])
                time.sleep(1 + attempt)
                continue
            if r.status_code < 400:
                try:
                    return r.json() if r.content else {}
                except ValueError:
                    return {}
            try:
                err = (r.json() or {}).get("error") or {}
            except ValueError:
                err = {}
            last = KalshiError(r.status_code, err.get("code", ""), err.get("message", ""))
            if r.status_code == 429 and attempt < retries - 1:
                time.sleep(1 + attempt)
                continue
            raise last
        raise last

    # ---- reads (no key needed) ----
    def open_hourly_events(self):
        return self._req("GET", "/events", params={"series_ticker": SERIES, "status": "open", "limit": 50}).get("events", [])

    def markets(self, event_ticker):
        ms = self._req("GET", "/markets", params={"event_ticker": event_ticker, "limit": 200}).get("markets", [])
        return [m for m in ms if m.get("status") in ("active", "open")]

    def market(self, ticker):
        return self._req("GET", f"/markets/{ticker}").get("market", {})

    def result(self, ticker):
        """("up"|"down"|None, final BTC price or None) once a market has settled."""
        m = self.market(ticker)
        if m.get("result") in ("yes", "no"):
            ev = m.get("expiration_value")
            return ("up" if m["result"] == "yes" else "down"), (float(ev) if ev else None)
        return None, None

    def orderbook(self, ticker, depth=10):
        ob = self._req("GET", f"/markets/{ticker}/orderbook", params={"depth": depth}).get("orderbook_fp") or {}
        yes = sorted(((float(p), float(s)) for p, s in ob.get("yes_dollars") or []), reverse=True)
        no = sorted(((float(p), float(s)) for p, s in ob.get("no_dollars") or []), reverse=True)
        yes_bid = yes[0][0] if yes else None
        no_bid = no[0][0] if no else None
        return {"yes_bid": yes_bid, "yes_ask": round(1 - no_bid, 4) if no_bid is not None else None,
                "no_bid": no_bid, "no_ask": round(1 - yes_bid, 4) if yes_bid is not None else None}

    # ---- account (needs the saved key) ----
    def balance(self):
        d = self._req("GET", "/portfolio/balance", auth=True)
        return float(d.get("balance_dollars") if d.get("balance_dollars") is not None else d.get("balance", 0) / 100)

    def positions(self, ticker=None):
        return self._req("GET", "/portfolio/positions",
                         params={"ticker": ticker, "limit": 100, "count_filter": "position"}, auth=True).get("market_positions", [])

    def order(self, order_id):
        return self._req("GET", f"/portfolio/orders/{order_id}", auth=True).get("order", {})

    def place(self, ticker, side, price, count, tif="immediate_or_cancel", client_id=None):
        """side: 'yes' or 'no'. price: dollars (0-1) of THAT side. Returns the order dict."""
        # Kalshi's book has one side (YES); buying NO means bidding YES-down, i.e. an ask at (1 - price).
        book_side, yes_price = ("bid", price) if side == "yes" else ("ask", round(1 - price, 4))
        body = {"ticker": ticker, "side": book_side, "count": str(int(count)), "price": f"{yes_price:.4f}",
                "time_in_force": tif, "self_trade_prevention_type": "maker",
                "client_order_id": client_id or ("btcai" + uuid.uuid4().hex[:14])}
        # Kalshi's own response has fill_count/average_fill_price/average_fee_paid at the top level.
        return self._req("POST", "/portfolio/events/orders", body=body, auth=True)

    def close(self, ticker, side, price, count, tif="immediate_or_cancel", client_id=None):
        """Sell back `count` of the side you hold, at `price` (that side's own price, e.g. its
        current bid). Mechanically this is an order on the opposite side (Kalshi has one book)."""
        opposite = "no" if side == "yes" else "yes"
        return self.place(ticker, opposite, round(1 - price, 4), count, tif=tif, client_id=client_id)

    def cancel(self, order_id):
        return self._req("DELETE", f"/portfolio/events/orders/{order_id}", auth=True)
