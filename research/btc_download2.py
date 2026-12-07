"""BTC 1-minute closes from Coinbase for the last N days -> data_hourly/btc.json.gz  (python btc_download2.py 18)"""
import json, os, sys, time, urllib.request, gzip
CB = "https://api.coinbase.com/api/v3/brokerage/market/products/BTC-USD/candles"
days = float(sys.argv[1]) if len(sys.argv) > 1 else 18
end = int(time.time()); start = int(end - days * 86400)
out = {}
t = start
while t < end:
    e = min(t + 300 * 60, end)
    url = f"{CB}?start={t}&end={e}&granularity=ONE_MINUTE&limit=350"
    for attempt in range(6):
        try:
            d = json.load(urllib.request.urlopen(url, timeout=30))
            for c in d.get("candles", []): out[int(c["start"])] = float(c["close"])
            break
        except Exception:
            time.sleep(1 + attempt)
    t = e
os.makedirs("data_hourly", exist_ok=True)
gzip.open("data_hourly/btc.json.gz", "wt").write(json.dumps(out))
print("btc minutes", len(out), "from", min(out) if out else None, "to", max(out) if out else None)
