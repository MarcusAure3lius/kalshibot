"""Download Kalshi's hourly BTC ladder (KXBTCD) for research/hourly_edge.py.

    python hourly_download.py 168      # last 168 settled hours: minute candles for the 24 busiest strikes
    python hourly_download.py 168 trades   # also every trade on the 6 busiest strikes of each hour
"""
import json, time, urllib.request, urllib.error, sys, os, concurrent.futures as cf
B = "https://api.elections.kalshi.com/trade-api/v2"
def get(p, tries=5):
    for i in range(tries):
        try:
            return json.load(urllib.request.urlopen(B + p, timeout=30))
        except urllib.error.HTTPError as e:
            if e.code == 429: time.sleep(1 + i); continue
            raise
        except Exception:
            time.sleep(1 + i)
    raise RuntimeError(p)
hours = int(sys.argv[1]) if len(sys.argv) > 1 else 168
events, cursor = [], None
while len(events) < hours:
    d = get(f"/events?series_ticker=KXBTCD&status=settled&limit=200" + (f"&cursor={cursor}" if cursor else ""))
    events += d["events"]; cursor = d.get("cursor")
    if not cursor: break
events = events[:hours]
os.makedirs("data_hourly", exist_ok=True)
open("data_hourly/candles.jsonl", "a").close()
out = open("data_hourly/candles.jsonl", "a")
done = {json.loads(l)["ticker"] for l in open("data_hourly/candles.jsonl")} if os.path.getsize("data_hourly/candles.jsonl") else set()
def one(m, close, open_):
    if m["ticker"] in done: return None
    c = get(f"/series/KXBTCD/markets/{m['ticker']}/candlesticks?start_ts={open_}&end_ts={close}&period_interval=1")
    return {"ticker": m["ticker"], "event": m["event_ticker"], "strike": m.get("floor_strike"), "result": m.get("result"),
            "open": open_, "close": close, "volume": float(m.get("volume_fp") or m.get("volume") or 0),
            "candles": c.get("candlesticks", [])}
t0 = time.time()
for i, e in enumerate(events):
    ms = get(f"/markets?event_ticker={e['event_ticker']}&limit=200")["markets"]
    if not ms: continue
    from datetime import datetime
    ts = lambda s: int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    close, open_ = ts(ms[0]["close_time"]), ts(ms[0]["open_time"])
    ms = sorted(ms, key=lambda m: -float(m.get("volume_fp") or m.get("volume") or 0))[:24]
    with cf.ThreadPoolExecutor(6) as ex:
        for r in ex.map(lambda m: one(m, close, open_), ms):
            if r: out.write(json.dumps(r) + "\n")
    out.flush()
    if i % 12 == 0: print(i, e["event_ticker"], round(time.time() - t0), "s", flush=True)
print("done", len(events), "hours")

if len(sys.argv) > 2 and sys.argv[2] == "trades":
    rows = [json.loads(l) for l in open("data_hourly/candles.jsonl")]
    by_hour = {}
    for r in rows: by_hour.setdefault(r["close"], []).append(r)
    targets = [m for h in sorted(by_hour, reverse=True)[:hours] for m in sorted(by_hour[h], key=lambda m: -m["volume"])[:6]]
    done = set(open("data_hourly/trades_done.txt").read().split()) if os.path.exists("data_hourly/trades_done.txt") else set()
    tout, dn = open("data_hourly/trades.jsonl", "a"), open("data_hourly/trades_done.txt", "a")
    def pull(m):
        if m["ticker"] in done: return None
        cur, tr = None, []
        while True:
            d = get(f"/markets/trades?ticker={m['ticker']}&limit=1000" + (f"&cursor={cur}" if cur else ""))
            tr += [[t["created_time"], t["taker_side"], float(t["yes_price_dollars"]), float(t["count_fp"])] for t in d["trades"]]
            cur = d.get("cursor")
            if not cur or not d["trades"]: return m, tr
    with cf.ThreadPoolExecutor(8) as ex:
        for res in ex.map(pull, targets):
            if not res: continue
            m, tr = res
            tout.write(json.dumps({"ticker": m["ticker"], "close": m["close"], "open": m["open"], "result": m["result"], "trades": tr}) + "\n")
            dn.write(m["ticker"] + "\n"); tout.flush(); dn.flush()
    print("trades done")
