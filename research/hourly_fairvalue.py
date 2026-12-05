"""Backtest the pro methods on the hourly ladder with INDEPENDENT Coinbase BTC spot:
 (1) a fair-value model (lognormal P(close>strike) from spot+vol) vs the market, and
 (2) cross-strike monotonicity/smoothness arbitrage.
Does trading the model-vs-market gap beat plainly buying favorites?
"""
import json, gzip, math, os, statistics, collections

D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_hourly")
f = lambda x: float(x) if x not in (None, "") else None
fee = lambda p: 0.07 * p * (1 - p)
Phi = lambda z: 0.5 * (1 + math.erf(z / math.sqrt(2)))


def load():
    ev = collections.defaultdict(list)
    for l in open(os.path.join(D, "candles.jsonl")):
        r = json.loads(l); ev[r["event"]].append(r)
    btc = {int(k): v for k, v in json.load(gzip.open(os.path.join(D, "btc.json.gz"), "rt")).items()}
    return ev, btc


def sigma_at(btc, t, win=1800):
    """per-second vol from 1-min BTC log returns over the last `win` seconds ending at t."""
    pts = [(m, btc[m]) for m in range(t - win, t + 1, 60) if m in btc]
    if len(pts) < 8:
        return None
    r2 = [math.log(pts[i][1] / pts[i - 1][1]) ** 2 for i in range(1, len(pts))]
    return math.sqrt(sum(r2) / len(r2) / 60)


def quote(cands, cut):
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


def spot_at(btc, t):
    for dt in range(0, 180, 60):
        if t - dt in btc:
            return btc[t - dt]
    return None


def run(ev, btc, left_min, lo, hi, mode, edge_thr=0.0, maxspread=0.03):
    """mode: 'nearest' = buy favorite nearest band middle; 'bestedge' = buy strike with best model edge;
    'filtered' = nearest-band favorite but only if model edge >= edge_thr. maker P&L per event."""
    rows = []
    for name, strikes in ev.items():
        cl = strikes[0]["close"]; cut = cl - left_min * 60
        spot = spot_at(btc, cut); sig = sigma_at(btc, cut)
        if spot is None or not sig:
            continue
        tleft = max(1, cl - cut)
        cand = []
        for r in strikes:
            q = quote(r["candles"], cut)
            if not q:
                continue
            b, a = q
            if a >= 1 or b <= 0 or a - b > maxspread:
                continue
            mid = (a + b) / 2; yes = mid >= 0.5
            fav = mid if yes else 1 - mid
            if not (lo <= fav < hi):
                continue
            # lognormal fair value, no drift
            z = math.log(spot / r["strike"]) / (sig * math.sqrt(tleft))
            p_yes = Phi(z)
            p_side = p_yes if yes else 1 - p_yes
            mk = b if yes else 1 - a                 # maker buy price (rest at favorite bid)
            ask = a if yes else 1 - b
            won = (r["result"] == "yes") == yes
            e = p_side - ask                         # model edge vs the price you'd pay
            cand.append((e, cl, won - mk, won - ask - fee(ask), fav, int(won), abs(fav - (lo + hi) / 2)))
        if not cand:
            continue
        if mode == "nearest":
            pick = min(cand, key=lambda c: c[6])
        elif mode == "bestedge":
            pick = max(cand, key=lambda c: c[0])
        else:  # filtered
            ok = [c for c in cand if c[0] >= edge_thr]
            if not ok:
                continue
            pick = min(ok, key=lambda c: c[6])
        rows.append(pick[1:6])
    return rows


def stat(name, rows):
    if not rows:
        print(f"{name:46s} 0"); return
    by = collections.defaultdict(list)
    for r in rows:
        by[r[0]].append(r[1])
    hrs = sorted(by); pnl = [statistics.mean(by[h]) for h in hrs]
    m = statistics.mean(pnl); se = statistics.pstdev(pnl) / math.sqrt(len(pnl)) if len(pnl) > 1 else 0
    half = len(hrs) // 2
    o = statistics.mean(pnl[:half]) if half else 0; n = statistics.mean(pnl[half:]) if half else 0
    print(f"{name:44s} hrs{len(hrs):>4} n{len(rows):>5} | maker {m*100:+5.2f}±{se*100:.2f} | 1st {o*100:+5.2f} 2nd {n*100:+5.2f}")


def main():
    ev, btc = load()
    print(f"loaded {len(ev)} hours, {len(btc)} BTC minutes\n")
    print("=== does the FAIR-VALUE MODEL beat plain favorite-buying? (85-98c, 10m left, maker) ===")
    stat("plain: nearest ~90c favorite", run(ev, btc, 10, .85, .98, "nearest"))
    stat("best model-edge strike in band", run(ev, btc, 10, .85, .98, "bestedge"))
    for thr in (0.0, 0.01, 0.02, 0.03):
        stat(f"favorite only if model-ask >= {thr*100:+.0f}c", run(ev, btc, 10, .85, .98, "filtered", thr))
    print("\n=== same at 5 min left ===")
    stat("plain nearest ~90c", run(ev, btc, 5, .85, .98, "nearest"))
    stat("best model-edge", run(ev, btc, 5, .85, .98, "bestedge"))
    stat("model-ask >= +1c", run(ev, btc, 5, .85, .98, "filtered", 0.01))

    # ---- monotonicity / smoothness arb ----
    print("\n=== CROSS-STRIKE MONOTONICITY: how often is the ladder mispriced, and is it tradeable? ===")
    viol = 0; tot = 0; wins = []
    for name, strikes in ev.items():
        cl = strikes[0]["close"]; cut = cl - 10 * 60
        lad = []
        for r in strikes:
            q = quote(r["candles"], cut)
            if q:
                lad.append((r["strike"], (q[0] + q[1]) / 2, q, r["result"]))
        lad.sort()
        tot += 1
        # a violation: a higher strike with a higher yes_mid than the strike just below it
        for i in range(1, len(lad)):
            if lad[i][1] > lad[i - 1][1] + 0.02:         # higher strike priced >2c above lower strike = cheap-NO / rich
                viol += 1
                # the lower strike's YES is relatively cheap: buy it as maker, hold
                s, mid, (b, a), res = lad[i - 1]
                mk = b; won = res == "yes"
                wins.append(won - mk)
                break
    print(f"  hours with a >2c monotonicity break: {viol}/{tot}")
    if wins:
        print(f"  buying the cheap side on a break: maker {statistics.mean(wins)*100:+.2f}c over {len(wins)} hours")


if __name__ == "__main__":
    main()
