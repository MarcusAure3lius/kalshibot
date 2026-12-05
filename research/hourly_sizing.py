"""Hourly ladder: which entry and contract size make the most money? Run hourly_download.py 336 first.
Tunes on the older 2/3 of the hours, checks on the newest 1/3. A resting bid only counts as filled if a
trade printed at or through it in the next minute (bids fill when the price dips, as in real life)."""

import json, collections, itertools, math, sys
f = lambda x: float(x) if x not in (None, "") else None
fee = lambda p: math.ceil(0.07 * p * (1 - p) * 10000 - 1e-9) / 10000
hours = collections.defaultdict(list)
for line in open(sys.argv[1] if len(sys.argv) > 1 else "data_hourly/candles.jsonl"):
    r = json.loads(line)
    if r.get("result") not in ("yes", "no"):
        continue
    q = {}
    for c in r["candles"]:
        L = round((r["close"] - c["end_period_ts"]) / 60)
        b, a = f(c["yes_bid"].get("close_dollars")), f(c["yes_ask"].get("close_dollars"))
        lo, hi = f(c["price"].get("low_dollars")), f(c["price"].get("high_dollars"))
        if b is None or a is None or b <= 0 or a >= 1:
            continue
        q[L] = (b, a, lo, hi)
    hours[r["close"]].append((r["ticker"], r["result"] == "yes", q))
H = sorted(hours)
cut = len(H) * 2 // 3
TUNE, HOLD = H[:cut], H[cut:]
print(f"{len(H)} hours: tune {len(TUNE)}, holdout {len(HOLD)}")


def fav(q, L, maxspread):
    if L not in q:
        return None
    b, a, lo, hi = q[L]
    if a - b > maxspread + 1e-9:
        return None
    return (True, b, a) if (a + b) / 2 >= .5 else (False, round(1 - a, 4), round(1 - b, 4))


def maker_fill(q, L, yes_side, px):
    """Did a trade print at or through our bid during the next minute?"""
    n = q.get(L - 1)
    if not n or n[2] is None:
        return False
    return (n[2] <= px + 1e-9) if yes_side else (n[3] >= 1 - px - 1e-9)


def hour_buys(k, legs, entry, maxbuys, maxspread=0.02):
    """List of (price paid incl fee, won) for one hour, in time order."""
    used, buys = set(), []
    events = []
    for leg in legs:
        lo, hi, tgt, start = leg
        for L in range(start, 1, -1):
            events.append((L, leg))
    events.sort(key=lambda e: -e[0])
    for L, (lo, hi, tgt, start) in events:
        if len(buys) >= maxbuys:
            break
        best = None
        for tk, yes, q in hours[k]:
            if tk in used:
                continue
            fv = fav(q, L, maxspread)
            if fv and lo - 1e-9 <= fv[2] <= hi + 1e-9:
                d = abs(fv[2] - tgt)
                if best is None or d < best[0]:
                    best = (d, tk, yes, q, fv)
        if not best:
            continue
        _, tk, yes, q, (sy, b, a) = best
        won = sy == yes
        px = round(b + 0.01, 2) if b + 0.01 < a - 1e-9 else b
        if entry == "taker":
            buys.append((a + fee(a), won)); used.add(tk)
        elif maker_fill(q, L, sy, px):
            buys.append((px, won)); used.add(tk)
        elif entry == "hybrid":
            nf = fav(q, L - 1, 0.03)
            if nf and nf[0] == sy and lo - 1e-9 <= nf[2] <= hi + 1e-9:
                buys.append((nf[2] + fee(nf[2]), won)); used.add(tk)
    return buys


def score(keys, legs, entry, maxbuys):
    tot, n, per_hour = 0.0, 0, []
    for k in keys:
        b = hour_buys(k, legs, entry, maxbuys)
        p = sum((1 if w else 0) - c for c, w in b)
        tot += p; n += len(b); per_hour.append(p)
    m = tot / len(keys)
    se = (sum((x - m) ** 2 for x in per_hour) / (len(per_hour) - 1)) ** .5 / len(per_hour) ** .5
    return m, se, (tot / n if n else 0), n / len(keys)




def sim(legs, entry, maxbuys, maxspread, size_pct, hour_pct, keys, vault=0.5, start=100.0, haircut=0.0):
    """Compounding paper account: each buy spends size_pct of the tradable balance (at most hour_pct of
    it per hour), half of each winning hour goes to the vault. haircut = assume the edge is smaller."""
    bal, locked, peak, mdd = start, 0.0, start, 0.0
    for k in keys:
        cap, spent, pnl = hour_pct * bal, 0.0, 0.0
        for c, w in hour_buys(k, legs, entry, maxbuys, maxspread):
            c += haircut
            n = min(max(1, int(size_pct * bal / c)), int((cap - spent) / c))
            if n < 1:
                break
            spent += n * c; pnl += n * ((1 if w else 0) - c)
        bal += pnl
        if pnl > 0:
            locked += pnl * vault; bal -= pnl * vault
        peak = max(peak, bal + locked); mdd = max(mdd, 1 - (bal + locked) / peak)
        if bal < 1:
            break
    return bal + locked, locked, mdd


if __name__ == "__main__":
    for name, (legs, e, mb, ms) in {
            "draft as it was (70-90c + 94-99c, bids)": ([(.70, .90, .80, 10), (.94, .99, .97, 5)], "maker", 10, .02),
            "95-99c last 5 min, buy the ask (new default)": ([(.95, .99, .97, 5)], "taker", 8, .03)}.items():
        print(name)
        for sp, hp in ((0.02, .25), (0.05, .5), (0.10, .5), (0.20, 1.0), (0.30, 1.0)):
            a, h, cut = sim(legs, e, mb, ms, sp, hp, H), sim(legs, e, mb, ms, sp, hp, HOLD), sim(legs, e, mb, ms, sp, hp, H, haircut=.005)
            print(f"  {sp*100:3.0f}% a buy, {hp*100:3.0f}%/hr | all hours $100 -> ${a[0]:.2f}, worst drop {a[2]*100:.0f}%"
                  f" | newest third ${h[0]:.2f} | edge 0.5c smaller ${cut[0]:.2f}")
