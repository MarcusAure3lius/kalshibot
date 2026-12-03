"""Download data for the mid-favorite confidence study.

python midfav_download.py 3000

1. The last N settled KXBTC15M windows with Kalshi's 1-minute candles (yes bid/ask/last per minute).
2. Coinbase BTC-USD 1-minute candles covering the same span (for the bot's Bitcoin model).
Writes research/data_midfav/{markets.json, candles.json.gz, btc.json.gz}. Public endpoints, no key needed.
"""
import asyncio, aiohttp, datetime as dt, gzip, json, os, sys, time

K = "https://api.elections.kalshi.com/trade-api/v2"
CB = "https://api.coinbase.com/api/v3/brokerage/market/products/BTC-USD/candles"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_midfav")
os.makedirs(OUT, exist_ok=True)
sem = asyncio.Semaphore(8)


def ts(iso):
    return int(dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


async def get(s, url, params):
    for attempt in range(8):
        async with sem:
            try:
                async with s.get(url, params=params, timeout=aiohttp.ClientTimeout(total=30)) as r:
                    if r.status == 429:
                        await asyncio.sleep(1 + attempt); continue
                    r.raise_for_status()
                    return await r.json()
            except Exception:
                await asyncio.sleep(1 + attempt)
    raise RuntimeError(url)


async def markets(s, n):
    out, cur = [], None
    while len(out) < n:
        d = await get(s, K + "/markets", {"series_ticker": "KXBTC15M", "status": "settled", "limit": 200,
                                          **({"cursor": cur} if cur else {})})
        out += d["markets"]; cur = d.get("cursor")
        if not cur:
            break
    keep = ("ticker", "open_time", "close_time", "floor_strike", "expiration_value", "result")
    return [{k: m.get(k) for k in keep} for m in out[:n] if m.get("result") in ("yes", "no")]


def f(x):
    return None if x in (None, "") else float(x)


async def candles(s, m):
    d = await get(s, f"{K}/series/KXBTC15M/markets/{m['ticker']}/candlesticks",
                  {"start_ts": ts(m["open_time"]), "end_ts": ts(m["close_time"]), "period_interval": 1})
    rows = []
    for c in d.get("candlesticks", []):
        rows.append([c["end_period_ts"],
                     f(c["yes_bid"].get("close_dollars")), f(c["yes_ask"].get("close_dollars")),
                     f(c["yes_bid"].get("high_dollars")), f(c["yes_ask"].get("low_dollars")),
                     f(c["yes_bid"].get("low_dollars")), f(c["yes_ask"].get("high_dollars")),
                     f(c.get("volume_fp"))])
    return m["ticker"], rows


async def btc(s, start, end):
    out = {}
    t = start
    while t < end:
        e = min(t + 300 * 60, end)
        d = await get(s, CB, {"start": t, "end": e, "granularity": "ONE_MINUTE", "limit": 350})
        for c in d.get("candles", []):
            out[int(c["start"])] = [float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"])]
        t = e
    return out


async def main(n):
    async with aiohttp.ClientSession() as s:
        ms = await markets(s, n)
        json.dump(ms, open(os.path.join(OUT, "markets.json"), "w"))
        print("markets", len(ms), ms[-1]["open_time"], "->", ms[0]["close_time"], flush=True)
        res, done = {}, 0
        for chunk in range(0, len(ms), 200):
            for tk, rows in await asyncio.gather(*(candles(s, m) for m in ms[chunk:chunk + 200])):
                res[tk] = rows
            done += len(ms[chunk:chunk + 200]); print("candles", done, flush=True)
        with gzip.open(os.path.join(OUT, "candles.json.gz"), "wt") as fh:
            json.dump(res, fh)
        start = min(ts(m["open_time"]) for m in ms) - 3600
        end = max(ts(m["close_time"]) for m in ms) + 60
        b = await btc(s, start, end)
        with gzip.open(os.path.join(OUT, "btc.json.gz"), "wt") as fh:
            json.dump(b, fh)
        print("btc minutes", len(b), flush=True)


if __name__ == "__main__":
    t0 = time.time()
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 3000))
    print(f"done in {time.time() - t0:.0f}s")
