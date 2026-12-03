"""BRTI proxy. Kalshi settles on CF Benchmarks' BRTI, which blends several big USD
exchanges. We take the median of Coinbase, Kraken and Bitstamp, then correct the
remaining gap ("basis") every window using Kalshi's published target, which is the
real BRTI 60-second average."""
import asyncio
import json
import math
import os
import statistics
import time

import websockets

import config


class Source:
    def __init__(self, name, max_age):
        self.name, self.price, self.updated, self.max_age = name, None, 0.0, max_age

    def fresh(self):
        # Kraken and Bitstamp only send on trades/changes, so they go quiet for a few seconds
        return self.price is not None and time.time() - self.updated < self.max_age

    def set(self, p):
        self.price, self.updated = float(p), time.time()


class CompositeFeed:
    def __init__(self):
        self.sources = {"coinbase": Source("coinbase", config.STALE_FEED_S),
                        "kraken": Source("kraken", 20), "bitstamp": Source("bitstamp", 20)}
        self.basis = 0.0                    # BRTI minus our median, learned each window
        self.basis_history = []
        self.restored = False
        self._restore_basis()

    # ---------- calibration that survives restarts ----------
    CALIBRATION_MAX_AGE_S = 2 * 3600

    def _restore_basis(self):
        """A restart within 2 hours reuses the last measured gap, so trading resumes right away
        instead of waiting for the next window to open. It's re-measured at every window anyway."""
        try:
            with open(config.CALIBRATION_FILE) as f:
                d = json.load(f)
            hist = [float(x) for x in d.get("history", [])]
            if hist and time.time() - float(d.get("saved", 0)) < self.CALIBRATION_MAX_AGE_S:
                self.basis_history = hist[-12:]
                self.basis = statistics.median(self.basis_history)
                self.restored = True
        except (OSError, ValueError, TypeError):
            pass

    def _save_basis(self):
        try:
            os.makedirs(os.path.dirname(config.CALIBRATION_FILE), exist_ok=True)
            tmp = config.CALIBRATION_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"history": self.basis_history, "saved": time.time()}, f)
            os.replace(tmp, config.CALIBRATION_FILE)
        except OSError:
            pass

    # ---------- price ----------
    @property
    def raw(self):
        live = [s.price for s in self.sources.values() if s.fresh()]
        return statistics.median(live) if live else None

    @property
    def price(self):
        r = self.raw
        return r + self.basis if r is not None else None

    def fresh(self):
        return sum(s.fresh() for s in self.sources.values()) >= 1

    @property
    def calibrated(self):
        return bool(self.basis_history)

    def live_count(self):
        return sum(s.fresh() for s in self.sources.values())

    def learn_basis(self, official, ours_raw):
        """official = Kalshi target (true BRTI avg); ours_raw = our raw median avg, same span."""
        if official and ours_raw:
            gap = official - ours_raw
            self.basis_history = (self.basis_history + [gap])[-12:]
            self.basis = statistics.median(self.basis_history)
            self._save_basis()

    # ---------- streams ----------
    async def run(self):
        await asyncio.gather(self._loop(self._coinbase, "coinbase"),
                             self._loop(self._kraken, "kraken"),
                             self._loop(self._bitstamp, "bitstamp"))

    async def _loop(self, fn, name):
        while True:
            try:
                await fn(self.sources[name])
            except Exception as e:
                print(f"[{name}] reconnecting: {e}")
            await asyncio.sleep(2)

    async def _recv(self, ws, handle, silence=20):
        last = time.time()
        while True:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=5)
            except asyncio.TimeoutError:
                if time.time() - last > silence:
                    return
                continue
            last = time.time()
            handle(json.loads(raw))

    async def _coinbase(self, src):
        async with websockets.connect("wss://ws-feed.exchange.coinbase.com", ping_interval=20) as ws:
            await ws.send(json.dumps({"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["ticker"]}))

            def h(m):
                if m.get("type") == "ticker" and m.get("best_bid") and m.get("best_ask"):
                    src.set((float(m["best_bid"]) + float(m["best_ask"])) / 2)
            await self._recv(ws, h)

    async def _kraken(self, src):
        async with websockets.connect("wss://ws.kraken.com/v2", ping_interval=20) as ws:
            await ws.send(json.dumps({"method": "subscribe",
                                      "params": {"channel": "ticker", "symbol": ["BTC/USD"]}}))

            def h(m):
                if m.get("channel") == "ticker":
                    for d in m.get("data", []):
                        if d.get("bid") and d.get("ask"):
                            src.set((d["bid"] + d["ask"]) / 2)
            await self._recv(ws, h, silence=60)

    async def _bitstamp(self, src):
        async with websockets.connect("wss://ws.bitstamp.net", ping_interval=20) as ws:
            await ws.send(json.dumps({"event": "bts:subscribe", "data": {"channel": "live_trades_btcusd"}}))

            def h(m):
                if m.get("event") == "trade":
                    src.set(m["data"]["price"])
            await self._recv(ws, h, silence=60)


async def seed_sigma(session):
    url = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
    async with session.get(url, params={"granularity": 60}) as r:
        rows = sorted(await r.json())
    closes = [row[4] for row in rows]
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:])]
    return statistics.pstdev(rets) / math.sqrt(60)
