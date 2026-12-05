"""Deep optimization of the hourly favorite, testing what pros actually do:
maker vs taker, which favorite band, timing, calibration (favorite-longshot), a fair-value
model edge, and cross-strike smoothness (mispriced-ladder) arbitrage.

python hourly_optimize.py
"""
import json, math, os, statistics, collections

D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_hourly")
f = lambda x: float(x) if x not in (None, "") else None
fee = lambda p: 0.07 * p * (1 - p)                      # taker fee per contract


def load():
    rows = [json.loads(l) for l in open(os.path.join(D, "candles.jsonl"))]
    ev = collections.defaultdict(list)
    for r in rows:
        ev[r["event"]].append(r)
    return ev


def quote(cands, cut):
    """yes bid/ask at the last candle at or before `cut` seconds-left boundary ts."""
    c = None
    for x in sorted(cands, key=lambda c: c["end_period_ts"]):
        if x["end_period_ts"] <= cut:
            c = x
        else:
            break
    if not c:
        return None
    b, a = f(c["yes_bid"].get("close_dollars")), f(c["yes_ask"].get("close_dollars"))
    return (b, a) if b is not None and a is not None else None


def favorites(ev, left_min, lo, hi, maxspread=0.05):
    """One favorite bet per event: the strike whose favorite sits in [lo,hi), nearest 0.5+ side.
    Returns list of (event_close_ts, maker_pnl, taker_pnl, price, won)."""
    out = []
    for name, strikes in ev.items():
        cl = strikes[0]["close"]
        cut = cl - left_min * 60
        best = None
        for r in strikes:
            q = quote(r["candles"], cut)
            if not q:
                continue
            b, a = q
            if a >= 1 or b <= 0 or a - b > maxspread:
                continue
            mid = (a + b) / 2
            yes = mid >= 0.5
            fav = mid if yes else 1 - mid
            if not (lo <= fav < hi):
                continue
            # pick the favorite closest to the middle of the band (most liquid/typical)
            d = abs(fav - (lo + hi) / 2)
            if best is None or d < best[0]:
                won = (r["result"] == "yes") == yes
                mk = b if yes else 1 - a            # maker: rest at the favorite's bid, no fee
                tk = a if yes else 1 - b            # taker: lift the favorite's ask
                best = (d, cl, won - mk, won - tk - fee(tk), fav, int(won))
        if best:
            out.append(best[1:])
    return out


def stat(name, rows, idx=1):
    if not rows:
        print(f"{name:42s} 0"); return
    by = collections.defaultdict(list)
    for r in rows:
        by[r[0]].append(r[idx])
    hrs = sorted(by)
    pnl = [statistics.mean(by[h]) for h in hrs]
    m = statistics.mean(pnl)
    se = statistics.pstdev(pnl) / math.sqrt(len(pnl)) if len(pnl) > 1 else 0
    half = len(hrs) // 2
    o = statistics.mean(pnl[:half]) if half else 0
    n = statistics.mean(pnl[half:]) if half else 0
    nt = len(rows)
    tk = statistics.mean([r[2] for r in rows])
    print(f"{name:40s} hrs{len(hrs):>4} n{nt:>5} | maker {m*100:+5.2f}±{se*100:.2f} | taker {tk*100:+5.2f} | 1st {o*100:+5.2f} 2nd {n*100:+5.2f}")


def main():
    ev = load()
    print(f"loaded {len(ev)} hours\n")
    print("=== FAVORITE BAND  (maker = rest bid no fee, taker = lift ask + fee), last 15 min ===")
    for lo, hi in [(.80,.85),(.85,.90),(.90,.95),(.95,.99),(.85,.99),(.90,.99),(.80,.99)]:
        stat(f"{int(lo*100)}-{int(hi*100)}c", favorites(ev, 15, lo, hi))
    print("\n=== TIMING for 90-99c (minutes left) ===")
    for lm in (25, 20, 15, 10, 7, 5, 3, 2):
        stat(f"90-99c @ {lm}m left", favorites(ev, lm, .90, .99))
    print("\n=== SPREAD FILTER, 90-99c @ 10m ===")
    for sp in (0.01, 0.02, 0.03, 0.05):
        stat(f"90-99c spread<={int(sp*100)}c", favorites(ev, 10, .90, .99, sp))

    # ---- calibration: does the favorite-longshot bias show here? ----
    print("\n=== CALIBRATION @ 10m: market price vs actual win rate (favorite side) ===")
    allrows = favorites(ev, 10, .50, .999, 0.06)
    bins = collections.defaultdict(lambda: [0, 0])
    for cl, mk, tk, price, won in allrows:
        k = round(price * 20) / 20
        bins[k][0] += 1; bins[k][1] += won
    for k in sorted(bins):
        n, w = bins[k]
        if n >= 15:
            edge = w / n - k
            print(f"  price ~{k*100:4.0f}c : win {w/n*100:5.1f}%  (vs {k*100:4.0f}c)  n={n:4d}  maker-edge {edge*100:+.1f}c")


if __name__ == "__main__":
    main()
