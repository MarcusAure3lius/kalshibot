"""Is there an edge in the hourly BTC ladder? Run hourly_download.py first.
  1. Price accuracy: does the favorite win more often than its price, by time left and price band?
     Shown for a resting bid at the best bid (maker) and for buying the ask (taker, after the fee),
     with each hour counted once (strikes in the same hour move together) and split into older
     and newer halves of the data.
  2. Trade tape: who makes money, takers or makers, by trade size, price and time left.
"""
import json, collections
rows = [json.loads(l) for l in open("data_hourly/candles.jsonl")]
f = lambda x: float(x) if x not in (None, "") else None
fee = lambda p: 0.07 * p * (1 - p)
def snaps(lefts, lo, hi):
    per = collections.defaultdict(list)       # hour -> [(maker edge, taker edge, close)]
    for r in rows:
        cs = sorted(r["candles"], key=lambda c: c["end_period_ts"])
        for T in lefts:
            cut = r["close"] - 60 * T
            c = None
            for x in cs:
                if x["end_period_ts"] <= cut: c = x
                else: break
            if not c: continue
            b, a = f(c["yes_bid"].get("close_dollars")), f(c["yes_ask"].get("close_dollars"))
            if b is None or a is None or b <= 0 or a >= 1 or a - b > 0.05: continue
            mid = (a + b) / 2; yes = mid >= .5
            sm, sb, sa = (mid, b, a) if yes else (1 - mid, 1 - a, 1 - b)
            if not (lo <= sm < hi): continue
            w = (r["result"] == "yes") == yes
            per[r["close"]].append((w - sb, w - sa - fee(sa)))
    return per
def report(name, per):
    hrs = sorted(per)
    def ms(keys, i):
        v = [sum(x[i] for x in per[k]) / len(per[k]) for k in keys]
        m = sum(v) / len(v); se = (sum((x - m) ** 2 for x in v) / max(len(v) - 1, 1)) ** .5 / len(v) ** .5
        return m, se
    half = len(hrs) // 2
    a, b = ms(hrs, 0), ms(hrs, 1)
    o, n = ms(hrs[:half], 0), ms(hrs[half:], 0)
    print(f"{name:<44} hours {len(hrs):>3} | maker {a[0]*100:+5.2f}¢ ±{a[1]*100:.2f} | taker {b[0]*100:+5.2f}¢ | older {o[0]*100:+5.2f}¢  newer {n[0]*100:+5.2f}¢")
for name, lefts, lo, hi in [
    ("favorites 80-99c, last 20 min", [20,15,10,5,3,2], .80, .99),
    ("favorites 90-99c, last 20 min", [20,15,10,5,3,2], .90, .99),
    ("favorites 70-90c, last 20 min", [20,15,10,5,3,2], .70, .90),
    ("favorites 65-75c, last 20 min (mid-fav style)", [20,15,10,5,3,2], .65, .75),
    ("near coin flip 50-60c, last 20 min", [20,15,10,5,3,2], .50, .60),
    ("favorites 80-99c, 30-50 min left", [50,40,30], .80, .99),
    ("favorites 70-90c, 30-50 min left", [50,40,30], .70, .90),
]:
    report(name, snaps(lefts, lo, hi))

print()
from datetime import datetime
fee = lambda p: 0.07 * p * (1 - p)
ts = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
# accumulate per hour: sums of (contracts, taker pnl) per bucket
acc = collections.defaultdict(lambda: collections.defaultdict(lambda: [0.0, 0.0, 0.0]))   # bucket -> hour -> [contracts, taker gross pnl, taker fee]
tot_c = 0
for l in open("data_hourly/trades.jsonl"):
    m = json.loads(l); yes_won = m["result"] == "yes"
    for t, side, yp, n in m["trades"]:
        left = (m["close"] - ts(t)) / 60
        px = yp if side == "yes" else 1 - yp                 # price the taker paid for its side
        win = yes_won if side == "yes" else not yes_won
        g = (1.0 if win else 0.0) - px
        size = "1-9" if n < 10 else "10-99" if n < 100 else "100-999" if n < 1000 else "1000+"
        band = "longshot <30c" if px < .30 else "30-50c" if px < .50 else "50-70c" if px < .70 else "favorite 70-90c" if px < .90 else "heavy fav 90c+"
        when = "45-60 min" if left > 45 else "20-45 min" if left > 20 else "5-20 min" if left > 5 else "last 5 min"
        for b in ("ALL", "size " + size, "taker bought " + band, "time " + when, f"{when} | {band}"):
            a = acc[b][m["close"]]; a[0] += n; a[1] += g * n; a[2] += fee(px) * n
        tot_c += n
print(f"contracts analysed: {tot_c/1e6:.1f}M over {len(acc['ALL'])} hours\n")
print(f"{'bucket':<38} {'share':>6} | {'taker net':>9} | {'maker':>7} {'±':>5}")
def row(b):
    hrs = acc[b]; c = sum(v[0] for v in hrs.values())
    # per-hour contract-weighted maker return, then mean/se over hours
    vals = [(-v[1]) / v[0] for v in hrs.values() if v[0] > 0]
    w = [v[0] for v in hrs.values() if v[0] > 0]
    m = sum(x * y for x, y in zip(vals, w)) / sum(w)
    se = (sum(y * (x - m) ** 2 for x, y in zip(vals, w)) / sum(w)) ** .5 / len(vals) ** .5
    tk = (sum(v[1] for v in hrs.values()) - sum(v[2] for v in hrs.values())) / c
    print(f"{b:<38} {100*c/tot_c:>5.1f}% | {100*tk:>+8.2f}¢ | {100*m:>+6.2f}¢ {100*se:>5.2f}")
for b in ["ALL", "size 1-9", "size 10-99", "size 100-999", "size 1000+"]: row(b)
print()
for b in ["taker bought longshot <30c", "taker bought 30-50c", "taker bought 50-70c", "taker bought favorite 70-90c", "taker bought heavy fav 90c+"]: row(b)
print()
for b in ["time 45-60 min", "time 20-45 min", "time 5-20 min", "time last 5 min"]: row(b)
print()
for w in ["20-45 min", "5-20 min", "last 5 min"]:
    for band in ["longshot <30c", "favorite 70-90c", "heavy fav 90c+"]:
        if f"{w} | {band}" in acc: row(f"{w} | {band}")
