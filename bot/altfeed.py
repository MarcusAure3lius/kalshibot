"""Prices for the ETH / SOL / XRP charts on the dashboard (display only: no setup reads these).

- Spot: Coinbase's public websocket ticker for ETH-USD, SOL-USD, XRP-USD, sampled every 5 seconds.
  On start it backfills the last hour from Coinbase 1-minute candles so the charts aren't empty.
- Window: each coin's current 15-minute Kalshi market (KX{COIN}15M): its target price, open/close and the
  Up price, polled every 10 seconds.
"""
import asyncio
import collections
import json
import time

import websockets

import config
from bot.hourly import _ts, _f

ALTS = [("ETH", "ETH-USD", "KXETH15M"), ("SOL", "SOL-USD", "KXSOL15M"), ("XRP", "XRP-USD", "KXXRP15M")]
SAMPLE_S = 5


class AltPrices:
    def __init__(self):
        self.price = {c: None for c, _, _ in ALTS}
        self.path = {c: collections.deque(maxlen=3600 // SAMPLE_S) for c, _, _ in ALTS}   # 1 hour
        self.window = {c: None for c, _, _ in ALTS}

    async def run(self, session, client):
        await asyncio.gather(self._backfill(session), self._ws(), self._sample(), self._markets(client))

    async def _backfill(self, session):
        for coin, product, _ in ALTS:
            try:
                async with session.get(f"https://api.exchange.coinbase.com/products/{product}/candles",
                                       params={"granularity": 60}) as r:
                    rows = sorted(await r.json())
                now = time.time()
                old = [(int(t) + 60, float(c)) for t, _l, _h, _o, c, _v in rows if now - (int(t) + 60) < 3600]
                if old:
                    keep = list(self.path[coin])
                    self.path[coin].clear()
                    self.path[coin].extend([p for p in old if not keep or p[0] < keep[0][0]] + keep)
            except Exception:
                pass

    async def _ws(self):
        products = {p: c for c, p, _ in ALTS}
        while True:
            try:
                async with websockets.connect("wss://ws-feed.exchange.coinbase.com", ping_interval=20) as ws:
                    await ws.send(json.dumps({"type": "subscribe", "product_ids": list(products), "channels": ["ticker"]}))
                    async for raw in ws:
                        m = json.loads(raw)
                        if m.get("type") == "ticker" and m.get("product_id") in products and m.get("best_bid") and m.get("best_ask"):
                            self.price[products[m["product_id"]]] = (float(m["best_bid"]) + float(m["best_ask"])) / 2
            except Exception:
                await asyncio.sleep(5)

    async def _sample(self):
        while True:
            now = round(time.time())
            for c, p in self.price.items():
                if p is not None:
                    self.path[c].append((now, p))
            await asyncio.sleep(SAMPLE_S)

    async def _markets(self, client):
        while True:
            for coin, _, series in ALTS:
                try:
                    d = await client._req("GET", "/markets", params={"series_ticker": series, "status": "open", "limit": 10})
                    now = time.time()
                    best = None
                    for m in d.get("markets", []):
                        c = _ts(m["close_time"]) if m.get("close_time") else 0
                        if now < c <= now + config.WINDOW_SECONDS + 30 and (best is None or c < best[0]):
                            best = (c, m)
                    if best:
                        c, m = best
                        self.window[coin] = {"ticker": m["ticker"], "close": c, "open": c - config.WINDOW_SECONDS,
                                             "strike": _f(m.get("floor_strike")),
                                             "up_bid": _f(m.get("yes_bid_dollars")), "up_ask": _f(m.get("yes_ask_dollars"))}
                except Exception:
                    pass
            await asyncio.sleep(10)

    def state(self):
        """This 15-minute window only (every 10s), so frequent dashboard updates stay small."""
        now = time.time()
        out = {}
        for c, _, _ in ALTS:
            w = self.window[c]
            t0 = w["open"] if w else now - config.WINDOW_SECONDS
            pts = [p for p in self.path[c] if p[0] >= t0 - 1]
            step = [pts[i] for i in range(0, len(pts), 2)]
            if pts and (not step or step[-1] is not pts[-1]):
                step.append(pts[-1])
            out[c] = {"price": self.price[c], "window": w, "path": [[t, round(p, 6)] for t, p in step]}
        return out
