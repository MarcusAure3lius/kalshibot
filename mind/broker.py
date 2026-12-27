"""The AI bot's own door to your Kalshi account. Real money goes through here and nowhere else.

It can read the balance, positions and orders, and place or cancel orders on the BTC ladder.
Anything else (transfers, deposits, withdrawals) is not on the list and is refused.
"""
import asyncio
import base64
import os
import re
import time
import uuid
from urllib.parse import urlparse

import aiohttp

from . import feeds

PREFIX = "mind-"
ALLOWED = [("GET", r"/portfolio/balance"), ("GET", r"/portfolio/positions"), ("GET", r"/portfolio/orders"),
           ("GET", r"/portfolio/orders/[\w-]+"), ("POST", r"/portfolio/events/orders"),
           ("DELETE", r"/portfolio/events/orders/[\w-]+")]


class BrokerError(Exception):
    def __init__(self, message, unknown=False):
        super().__init__(message)
        self.unknown = unknown          # True: the order may or may not have reached Kalshi


def new_client_id():
    return PREFIX + uuid.uuid4().hex


def load_key(pem):
    from cryptography.hazmat.primitives import serialization
    text = pem.strip().replace("\\n", "\n")
    return serialization.load_pem_private_key(text.encode(), password=None)


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def yes_terms(side, price):
    """(bid|ask, YES price) that BUYS `side` at `price`."""
    return ("bid", price) if side == "yes" else ("ask", round(1 - price, 4))


class Account:
    def __init__(self, session, key_id, private_pem):
        self.session, self.key_id = session, key_id
        self.key = load_key(private_pem)
        self.base = os.environ.get("MIND_KALSHI_BASE") or feeds.KALSHI

    def _headers(self, method, path):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        stamp = str(int(time.time() * 1000))
        message = (stamp + method + urlparse(self.base).path + path).encode()
        if isinstance(self.key, Ed25519PrivateKey):
            signature = self.key.sign(message)
        else:
            signature = self.key.sign(message, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                                           salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
        return {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": stamp,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode()}

    async def _req(self, method, path, params=None, body=None):
        if not any(m == method and re.fullmatch(rx, path) for m, rx in ALLOWED):
            raise BrokerError(f"blocked: {method} {path} is not something this bot may do")
        write = method != "GET"
        for attempt in range(3):
            try:
                async with self.session.request(method, self.base + path, params=params, json=body,
                                                headers=self._headers(method, path),
                                                timeout=aiohttp.ClientTimeout(total=15)) as r:
                    data = await r.json(content_type=None) if r.content_length != 0 else {}
                    if r.status < 400:
                        return data or {}
                    err = (data or {}).get("error") or data or {}
                    text = f"Kalshi {r.status}: {err.get('code', '')} {err.get('details') or err.get('message', '')}".strip()
                    if r.status != 429:
                        raise BrokerError(text, unknown=write and r.status in (408, 500, 502, 503, 504))
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                if write:                                  # never resend a write blindly
                    raise BrokerError(f"no answer from Kalshi ({type(e).__name__})", unknown=True)
                text = f"no answer from Kalshi ({type(e).__name__})"
            await asyncio.sleep(0.5 * (attempt + 1))
        raise BrokerError(text)

    async def cash(self, shard=None):
        d = await self._req("GET", "/portfolio/balance")
        for b in d.get("balance_breakdown") or []:
            if shard is not None and int(b.get("exchange_index", 0)) == shard:
                return num(b.get("balance"))
        if shard is not None and d.get("balance_breakdown"):
            return 0.0
        return num(d["balance_dollars"]) if "balance_dollars" in d else num(d.get("balance")) / 100

    async def position(self, ticker):
        """Contracts held: positive is YES, negative is NO."""
        d = await self._req("GET", "/portfolio/positions", params={"ticker": ticker, "limit": "100"})
        return sum(num(p.get("position_fp", p.get("position"))) for p in d.get("market_positions", [])
                   if p.get("ticker") == ticker)

    async def orders(self, ticker):
        d = await self._req("GET", "/portfolio/orders", params={"ticker": ticker, "limit": "200"})
        return d.get("orders", [])

    async def order(self, order_id):
        return (await self._req("GET", f"/portfolio/orders/{order_id}"))["order"]

    async def place(self, ticker, book_side, yes_price, count, tif, client_id, post_only=False,
                    reduce_only=False, expires=None):
        body = {"ticker": ticker, "side": book_side, "count": str(int(count)), "price": f"{yes_price:.4f}",
                "time_in_force": tif, "self_trade_prevention_type": "taker_at_cross",
                "client_order_id": client_id, "cancel_order_on_pause": True}
        if post_only:
            body["post_only"] = True
        if reduce_only:
            body["reduce_only"] = True
        if expires:
            body["expiration_time"] = int(expires)
        return await self._req("POST", "/portfolio/events/orders", body=body)

    async def cancel(self, order_id, ticker):
        return await self._req("DELETE", f"/portfolio/events/orders/{order_id}", params={"market_ticker": ticker})
