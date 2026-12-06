"""Download data for the 15-minute ETH / SOL / XRP late-favorite study.

python coin15_download.py 3000

For each coin, the last N settled KX{COIN}15M windows with Kalshi's 1-minute candles
(yes bid/ask close, high, low, volume per minute).
Writes research/data_coin15/{COIN}_markets.json and {COIN}_candles.json.gz. Public endpoints, no key needed.
"""
import asyncio, aiohttp, datetime as dt, gzip, json, os, ssl, sys, time

K = "https://api.elections.kalshi.com/trade-api/v2"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_coin15")
COINS = ["ETH", "SOL", "XRP"]
os.makedirs(OUT, exist_ok=True)
sem = asyncio.Semaphore(8)


def ts(iso):
    return int(dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def f(x):
    return None if x in (None, "") else float(x)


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


async def markets(s, series, n):
    out, cur = [], None
    while len(out) < n:
        d = await get(s, K + "/markets", {"series_ticker": series, "status": "settled", "limit": 200,
                                          **({"cursor": cur} if cur else {})})
        out += d["markets"]; cur = d.get("cursor")
        if not cur:
            break
    keep = ("ticker", "open_time", "close_time", "floor_strike", "expiration_value", "result", "volume_fp")
    return [{k: m.get(k) for k in keep} for m in out[:n] if m.get("result") in ("yes", "no")]


async def candles(s, series, m):
    try:
        d = await get(s, f"{K}/series/{series}/markets/{m['ticker']}/candlesticks",
                      {"start_ts": ts(m["open_time"]), "end_ts": ts(m["close_time"]), "period_interval": 1})
    except RuntimeError:
        return m["ticker"], []
    rows = []
    for c in d.get("candlesticks", []):
        rows.append([c["end_period_ts"],
                     f(c["yes_bid"].get("close_dollars")), f(c["yes_ask"].get("close_dollars")),
                     f(c["yes_bid"].get("high_dollars")), f(c["yes_ask"].get("low_dollars")),
                     f(c["yes_bid"].get("low_dollars")), f(c["yes_ask"].get("high_dollars")),
                     f(c.get("volume_fp"))])
    return m["ticker"], rows


async def main(n, coins):
    ctx = None
    ca = os.path.expanduser("~/.ccr/ca-bundle.crt")
    if os.path.exists(ca):
        ctx = ssl.create_default_context(cafile=ca)
    async with aiohttp.ClientSession(trust_env=True, connector=aiohttp.TCPConnector(ssl=ctx) if ctx else None) as s:
        for coin in coins:
            series = f"KX{coin}15M"
            ms = await markets(s, series, n)
            json.dump(ms, open(os.path.join(OUT, f"{coin}_markets.json"), "w"))
            print(coin, "markets", len(ms), ms[-1]["open_time"], "->", ms[0]["close_time"], flush=True)
            res, done = {}, 0
            for chunk in range(0, len(ms), 200):
                for tk, rows in await asyncio.gather(*(candles(s, series, m) for m in ms[chunk:chunk + 200])):
                    res[tk] = rows
                done += len(ms[chunk:chunk + 200]); print(coin, "candles", done, flush=True)
            with gzip.open(os.path.join(OUT, f"{coin}_candles.json.gz"), "wt") as fh:
                json.dump(res, fh)


if __name__ == "__main__":
    t0 = time.time()
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 3000, sys.argv[2:] or COINS))
    print(f"done in {time.time() - t0:.0f}s")
