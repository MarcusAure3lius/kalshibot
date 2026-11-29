import os
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(os.path.join(DATA, "hist"), exist_ok=True)
import asyncio, aiohttp, json, os, sys, time, gzip
B = "https://api.elections.kalshi.com/trade-api/v2"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "hist")
sem = asyncio.Semaphore(6)
async def get(s, path, params):
    for attempt in range(6):
        async with sem:
            try:
                async with s.get(B + path, params=params, timeout=aiohttp.ClientTimeout(total=30)) as r:
                    if r.status == 429: await asyncio.sleep(1 + attempt); continue
                    r.raise_for_status(); return await r.json()
            except Exception as e:
                await asyncio.sleep(1 + attempt)
    raise RuntimeError(path)
async def markets(s, n):
    out, cur = [], None
    while len(out) < n:
        d = await get(s, "/markets", {"series_ticker": "KXBTC15M", "status": "settled", "limit": 200, **({"cursor": cur} if cur else {})})
        out += d["markets"]; cur = d.get("cursor")
        if not cur: break
    return out[:n]
async def trades(s, m):
    fn = f"{OUT}/{m['ticker']}.json.gz"
    if os.path.exists(fn): return
    out, cur = [], None
    while True:
        d = await get(s, "/markets/trades", {"ticker": m["ticker"], "limit": 1000, **({"cursor": cur} if cur else {})})
        out += [(t["created_time"], float(t["yes_price_dollars"]), float(t["count_fp"]), t["taker_side"]) for t in d["trades"]]
        cur = d.get("cursor")
        if not cur or not d["trades"]: break
    with gzip.open(fn, "wt") as f: json.dump({"m": {k: m.get(k) for k in ("ticker","open_time","close_time","floor_strike","expiration_value","result")}, "t": out}, f)
    print(m["ticker"], len(out), flush=True)
async def main(n):
    async with aiohttp.ClientSession() as s:
        ms = await markets(s, n)
        json.dump(ms, open(f"{OUT}/markets.json", "w"))
        print("markets", len(ms), ms[-1]["open_time"], "->", ms[0]["close_time"], flush=True)
        await asyncio.gather(*(trades(s, m) for m in ms))
asyncio.run(main(int(sys.argv[1])))
