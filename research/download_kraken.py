import os
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(os.path.join(DATA, "hist"), exist_ok=True)
import json, time, urllib.request, gzip, sys
start = int(sys.argv[1]); end = int(sys.argv[2])
since = str(start * 10**9); out = []
while True:
    for a in range(6):
        try:
            d = json.load(urllib.request.urlopen(f"https://api.kraken.com/0/public/Trades?pair=XBTUSD&count=1000&since={since}", timeout=30)); break
        except Exception as e:
            time.sleep(2 + a)
    if d.get("error"):
        print("err", d["error"], flush=True); time.sleep(5); continue
    rows = d["result"]["XXBTZUSD"]
    out += [(float(r[2]), float(r[0])) for r in rows]
    since = d["result"]["last"]
    if not rows or float(rows[-1][2]) >= end: break
    if len(out) % 20000 < 1000: print(len(out), time.strftime('%H:%M', time.gmtime(float(rows[-1][2]))), flush=True)
    time.sleep(1.1)
with gzip.open(os.path.join(DATA, "kraken.json.gz"), "wt") as f: json.dump(out, f)
print("done", len(out), flush=True)
