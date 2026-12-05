import json, os, time, urllib.request, gzip
CB="https://api.coinbase.com/api/v3/brokerage/market/products/BTC-USD/candles"
start,end=1795813200-120,1796508000+120
out={}
t=start
while t<end:
    e=min(t+300*60,end)
    url=f"{CB}?start={t}&end={e}&granularity=ONE_MINUTE&limit=350"
    for attempt in range(6):
        try:
            d=json.load(urllib.request.urlopen(url,timeout=30))
            for c in d.get("candles",[]): out[int(c["start"])]=float(c["close"])
            break
        except Exception as ex:
            time.sleep(1+attempt)
    t=e
gzip.open("data_hourly/btc.json.gz","wt").write(json.dumps(out))
print("btc minutes",len(out))
