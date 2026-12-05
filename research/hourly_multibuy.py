"""Which hourly (KXBTCD) setups had an edge, and does buying more than once help?
Run hourly_download.py first (candles.jsonl). Every result is per contract, each hour counted once
(strikes in the same hour move together), with the older and newer halves of the data shown apart.

maker = resting bid filled at the best bid, no fee (an upper bound: bids don't always fill)
taker = buying the ask and paying the 0.07*p*(1-p) fee
"""
import json, collections, sys

PATH = sys.argv[1] if len(sys.argv) > 1 else "data_hourly/candles.jsonl"
f = lambda x: float(x) if x not in (None, "") else None
fee = lambda p: 0.07 * p * (1 - p)

hours = collections.defaultdict(list)            # close -> [(strike, result_yes, {minutes_left: (bid, ask)})]
for line in open(PATH):
    r = json.loads(line)
    if r.get("result") not in ("yes", "no") or r.get("strike") is None:
        continue
    q = {}
    for c in r["candles"]:
        left = round((r["close"] - c["end_period_ts"]) / 60)
        b, a = f(c["yes_bid"].get("close_dollars")), f(c["yes_ask"].get("close_dollars"))
        if b is None or a is None or b <= 0 or a >= 1:
            continue
        q[left] = (b, a)
    hours[r["close"]].append((float(r["strike"]), r["result"] == "yes", q))
H = sorted(hours)
print(f"{len(H)} hours, {sum(len(v) for v in hours.values())} strikes\n")


def fav(q, left, maxspread=0.03):
    """(side_yes, fav_bid, fav_ask) at `left` minutes, or None."""
    if left not in q:
        return None
    b, a = q[left]
    if a - b > maxspread + 1e-9:
        return None
    if (a + b) / 2 >= 0.5:
        return True, b, a
    return False, round(1 - a, 4), round(1 - b, 4)


def summarize(name, per_hour):
    """per_hour: close -> list of (maker pnl, taker pnl) per contract."""
    ks = [k for k in H if per_hour.get(k)]
    if len(ks) < 10:
        print(f"{name:<58} too few hours ({len(ks)})")
        return
    def ms(keys, i):
        v = [sum(x[i] for x in per_hour[k]) / len(per_hour[k]) for k in keys]
        m = sum(v) / len(v)
        se = (sum((x - m) ** 2 for x in v) / max(len(v) - 1, 1)) ** .5 / len(v) ** .5
        return m, se
    half = len(ks) // 2
    mk, tk = ms(ks, 0), ms(ks, 1)
    o, n = ms(ks[:half], 0), ms(ks[half:], 0)
    per = sum(len(per_hour[k]) for k in ks) / len(ks)
    # $ per hour for 1 contract per buy, maker
    usd = sum(sum(x[0] for x in per_hour[k]) for k in ks) / len(ks)
    print(f"{name:<58} hrs {len(ks):>3} buys/hr {per:4.1f} | maker {mk[0]*100:+5.2f}¢ ±{mk[1]*100:.2f} "
          f"| taker {tk[0]*100:+5.2f}¢ | older {o[0]*100:+5.2f} newer {n[0]*100:+5.2f} | maker ${usd:+.3f}/hr")


def pnl(side_yes, won_yes, bid, ask):
    w = 1.0 if side_yes == won_yes else 0.0
    return (w - bid, w - ask - fee(ask))


def single(lefts, lo, hi, target=None):
    """One favorite per hour: first time in `lefts` (descending) a strike is in band; pick closest to target."""
    out = {}
    for k in H:
        for L in lefts:
            best = None
            for strike, yes, q in hours[k]:
                fv = fav(q, L)
                if not fv or not (lo <= fv[2] <= hi):
                    continue
                d = abs(fv[2] - (target or (lo + hi) / 2))
                if best is None or d < best[0]:
                    best = (d, yes, fv)
            if best:
                _, yes, (sy, b, a) = best
                out[k] = [pnl(sy, yes, b, a)]
                break
    return out


def ladder(lefts, lo, hi, target=0.85, mode="any"):
    """Pick a strike at the first time in band, then buy it again at each later time in `lefts`
    if its favorite is still in band. mode: any | up (only add if price rose since last buy, i.e. pyramiding)
    | down (only add if it fell: averaging down)."""
    out = {}
    for k in H:
        chosen, last, buys = None, None, []
        for L in lefts:
            if chosen is None:
                best = None
                for strike, yes, q in hours[k]:
                    fv = fav(q, L)
                    if fv and lo <= fv[2] <= hi:
                        d = abs(fv[2] - target)
                        if best is None or d < best[0]:
                            best = (d, strike, yes, q, fv)
                if best:
                    _, s, yes, q, fv = best
                    chosen = (s, yes, q, fv[0])
                    buys.append(pnl(fv[0], yes, fv[1], fv[2])); last = fv[2]
                continue
            s, yes, q, side = chosen
            fv = fav(q, L)
            if not fv or fv[0] != side or not (lo <= fv[2] <= 0.99):
                continue
            if mode == "up" and fv[2] <= last + 1e-9:
                continue
            if mode == "down" and fv[2] >= last - 1e-9:
                continue
            buys.append(pnl(side, yes, fv[1], fv[2])); last = fv[2]
        if buys:
            out[k] = buys
    return out


def spread_strikes(L, targets, lo=0.70, hi=0.97):
    """At `L` minutes left, buy the favorite closest to each target price on different strikes."""
    out = {}
    for k in H:
        used, buys = set(), []
        for t in targets:
            best = None
            for strike, yes, q in hours[k]:
                if strike in used:
                    continue
                fv = fav(q, L)
                if fv and lo <= fv[2] <= hi:
                    d = abs(fv[2] - t)
                    if d <= 0.03 and (best is None or d < best[0]):
                        best = (d, strike, yes, fv)
            if best:
                used.add(best[1]); buys.append(pnl(best[3][0], best[2], best[3][1], best[3][2]))
        if buys:
            out[k] = buys
    return out


def band_all(lefts, lo, hi):
    """Every strike/time where the favorite (or longshot, if hi<0.5 meaning underdog) is in band."""
    out = collections.defaultdict(list)
    for k in H:
        for strike, yes, q in hours[k]:
            for L in lefts:
                if L not in q:
                    continue
                b, a = q[L]
                if a - b > 0.03 + 1e-9:
                    continue
                for sy, sb, sa in ((True, b, a), (False, round(1 - a, 4), round(1 - b, 4))):
                    if lo <= sa <= hi:
                        out[k].append(pnl(sy, yes, sb, sa))
    return out


def monotonic_arb():
    """Yes on a lower strike + No on a higher strike always pays >= $1. Count minutes where buying both
    asks cost under $1 after fees (a locked profit), and where both resting bids would (maker)."""
    taker, maker, checks = [], 0, 0
    for k in H:
        for L in range(1, 59):
            pts = sorted((s, q[L]) for s, _, q in hours[k] if L in q)
            for i in range(len(pts)):
                for j in range(i + 1, len(pts)):
                    (k1, (b1, a1)), (k2, (b2, a2)) = pts[i], pts[j]
                    checks += 1
                    no_ask2, no_bid2 = 1 - b2, 1 - a2
                    cost = a1 + no_ask2 + fee(a1) + fee(no_ask2)
                    if cost < 1 - 1e-9:
                        taker.append((k, L, k1, k2, round(1 - cost, 4)))
                    if b1 + no_bid2 < 1 - 0.01:
                        maker += 1
    print(f"Cross-strike lock (Yes low strike + No high strike): {checks:,} strike-pair minutes checked")
    print(f"  taker locks after fees: {len(taker)}  (median edge {sorted(x[4] for x in taker)[len(taker)//2]*100:.1f}¢)" if taker
          else "  taker locks after fees: 0")
    print(f"  pairs where both resting bids sum under 99¢: {maker:,} ({100*maker/max(checks,1):.2f}%) — only pays if BOTH fill")


if __name__ == "__main__":
    late = [20, 15, 10, 5, 3, 2]
    print("== One buy per hour ==")
    summarize("late favorite 75-94c, closest to 85c (the current bot)", single(late, .75, .94, .85))
    summarize("late favorite 80-90c", single(late, .80, .90, .85))
    summarize("late favorite 90-97c", single(late, .90, .97, .93))
    summarize("convergence 94-99c, last 5 min", single([5, 4, 3, 2], .94, .99, .96))
    summarize("early favorite 75-94c, 30-50 min left", single([50, 45, 40, 35, 30], .75, .94, .85))
    summarize("mid-hour favorite 75-94c, 20-30 min left", single([30, 27, 24, 21], .75, .94, .85))
    print("\n== Several buys per hour on the same strike ==")
    summarize("ladder: buy at 20/15/10/5/3 min while in band", ladder(late[:-1], .75, .94))
    summarize("ladder from 30 min: 30/25/20/15/10/5", ladder([30, 25, 20, 15, 10, 5], .75, .94))
    summarize("pyramid: add only when price rose (20..3 min)", ladder(late[:-1], .75, .94, mode="up"))
    summarize("average down: add only when price fell", ladder(late[:-1], .75, .94, mode="down"))
    summarize("ladder every minute 20..2 (19 buys)", ladder(list(range(20, 1, -1)), .75, .94))
    print("\n== Several strikes at once ==")
    for L in (15, 10, 5):
        summarize(f"spread: favorites near 80/87/94c at {L} min left", spread_strikes(L, [.80, .87, .94]))
    print("\n== Every contract in a band (shows where the tilt lives) ==")
    for name, lefts, lo, hi in [
        ("longshots 3-15c, last 20 min", late, .03, .15),
        ("longshots 15-30c, last 20 min", late, .15, .30),
        ("coin flip 40-60c, last 20 min", late, .40, .60),
        ("favorites 70-80c, last 20 min", late, .70, .80),
        ("favorites 80-90c, last 20 min", late, .80, .90),
        ("favorites 90-97c, last 20 min", late, .90, .97),
        ("favorites 97-99c, last 5 min", [5, 4, 3, 2], .97, .99),
        ("favorites 80-94c, 40-59 min left", [59, 55, 50, 45, 40], .80, .94),
    ]:
        summarize(name, band_all(lefts, lo, hi))
    print()
    monotonic_arb()


def roll(lefts, lo, hi, target, max_per_strike=1):
    """Every minute in `lefts`, buy the favorite closest to `target` among strikes not yet bought
    max_per_strike times. Spreads buys across strikes and minutes."""
    out = {}
    for k in H:
        used, buys = collections.Counter(), []
        for L in lefts:
            best = None
            for strike, yes, q in hours[k]:
                if used[strike] >= max_per_strike:
                    continue
                fv = fav(q, L)
                if fv and lo <= fv[2] <= hi:
                    d = abs(fv[2] - target)
                    if best is None or d < best[0]:
                        best = (d, strike, yes, fv)
            if best:
                used[best[1]] += 1
                buys.append(pnl(best[3][0], best[2], best[3][1], best[3][2]))
        if buys:
            out[k] = buys
    return out


def tails(name, per_hour):
    v = sorted(sum(x[0] for x in b) for b in per_hour.values())
    if not v:
        return
    third = len(H) // 3
    ks = [k for k in H if per_hour.get(k)]
    parts = [ks[:len(ks)//3], ks[len(ks)//3:2*len(ks)//3], ks[2*len(ks)//3:]]
    pm = [sum(sum(x[0] for x in per_hour[k]) for k in p) / max(sum(len(per_hour[k]) for k in p), 1) * 100 for p in parts]
    losing = sum(1 for x in v if x < 0)
    print(f"   {name:<55} worst hour ${v[0]:+.2f} | losing hours {losing}/{len(v)} | thirds {pm[0]:+.2f} {pm[1]:+.2f} {pm[2]:+.2f}¢")


def combo(*legs):
    out = collections.defaultdict(list)
    for leg in legs:
        for k, b in leg.items():
            out[k] += b
    return out


def run_extra():
    print("\n== High-band designs: several buys spread over strikes and minutes ==")
    designs = {
        "A roll 90-98c near 95c, every min 10..2, new strike each": roll(list(range(10, 1, -1)), .90, .98, .95),
        "B roll 90-98c near 95c, every min 5..2": roll([5, 4, 3, 2], .90, .98, .95),
        "C roll 94-99c near 97c, every min 5..2": roll([5, 4, 3, 2], .94, .99, .97),
        "D roll 85-95c near 90c, every min 15..5": roll(list(range(15, 4, -1)), .85, .95, .90),
        "E roll 70-90c near 80c, every min 20..5": roll(list(range(20, 4, -1)), .70, .90, .80),
        "F same strike twice allowed, 90-98c, 10..2": roll(list(range(10, 1, -1)), .90, .98, .95, max_per_strike=2),
    }
    designs["G = A + C (two legs)"] = combo(designs["A roll 90-98c near 95c, every min 10..2, new strike each"],
                                            designs["C roll 94-99c near 97c, every min 5..2"])
    designs["H single 90-97c at 10 min + single 97-99c at 3 min"] = combo(single([10, 9, 8], .90, .97, .93),
                                                                         single([3, 2], .97, .99, .98))
    for n, d in designs.items():
        summarize(n, d)
    print("\nTail risk and stability (maker, 1 contract per buy):")
    for n, d in designs.items():
        tails(n[:55], d)
    tails("late favorite 75-94c (current bot)", single([20, 15, 10, 5, 3, 2], .75, .94, .85))
    tails("ladder same strike 20/15/10/5/3", ladder([20, 15, 10, 5, 3], .75, .94))


run_extra()
