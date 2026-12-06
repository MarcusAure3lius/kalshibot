"""Which late-favorite setup works best on the 15-minute ETH / SOL / XRP markets?

python coin15_download.py 3000, then python coin15_edge.py

One entry per window: the first minute-end snapshot inside the entry window where the favorite's ask
is inside the price band and the spread is tight. Held to settlement. Per contract, in cents.
  taker = buy the ask and pay the fee (no fill assumption).
  maker = rest a bid 1c over the best bid (never at/through the ask), no fee. It only counts as filled
          if the favorite's ask trades down to the bid during the next minute, so it fills when the price
          dips, like it does live. Unfilled bids skip the window.
Settings are ranked on the older 2/3 of windows and checked on the newest 1/3.
"""
import datetime as dt, gzip, itertools, json, math, os, statistics, sys

D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_coin15")
COINS = sys.argv[1:] or ["ETH", "SOL", "XRP"]


def ts(iso):
    return int(dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def fee(p):
    return math.ceil(0.07 * p * (1 - p) * 100 - 1e-9) / 100


def load(coin):
    ms = json.load(open(os.path.join(D, f"{coin}_markets.json")))
    C = json.load(gzip.open(os.path.join(D, f"{coin}_candles.json.gz"), "rt"))
    out = []
    for m in sorted(ms, key=lambda m: m["close_time"]):
        rows = C.get(m["ticker"]) or []
        if not rows:
            continue
        cl = ts(m["close_time"])
        snaps = {}
        for t, yb, ya, ybh, yal, ybl, yah, vol in rows:
            snaps[cl - t] = (yb, ya, ybh, yal, ybl, yah, vol or 0.0)
        out.append({"t": cl, "up": m["result"] == "yes", "snaps": snaps,
                    "vol": sum(r[7] or 0 for r in rows)})
    return out


def fav(s):
    """(side, bid, ask) of the favorite at a snapshot."""
    yb, ya = s[0], s[1]
    if yb is None or ya is None or yb <= 0 or ya >= 1:
        return None
    if (yb + ya) / 2 >= 0.5:
        return "up", yb, ya
    return "down", round(1 - ya, 2), round(1 - yb, 2)


def ask_low_next(nxt, side):
    """Lowest ask of `side` during the next minute."""
    if nxt is None:
        return None
    if side == "up":
        return nxt[3]
    return None if nxt[2] is None else round(1 - nxt[2], 2)


def trade(w, lo, hi, start_s, end_s, style, max_spread=0.03, trend=None):
    """Returns (price paid incl. fee, won) or None."""
    for left in range(start_s, end_s - 1, -60):
        s = w["snaps"].get(left)
        if not s:
            continue
        f = fav(s)
        if not f:
            continue
        side, bid, ask = f
        if not (lo - 1e-9 <= ask <= hi + 1e-9) or ask - bid > max_spread + 1e-9:
            continue
        if trend:
            prev = w["snaps"].get(left + 60)
            pf = fav(prev) if prev else None
            pa = (pf[2] if pf[0] == side else round(1 - pf[1], 2)) if pf else None
            if pa is None:
                continue
            if trend == "rise" and ask - pa < 0.01 - 1e-9:
                continue
            if trend == "fall" and ask - pa > -0.01 + 1e-9:
                continue
            if trend == "flat_or_rise" and ask - pa < -1e-9:
                continue
        won = w["up"] == (side == "up")
        if style == "taker":
            return ask + fee(ask), won
        px = round(bid + 0.01, 2) if bid + 0.01 < ask - 1e-9 else bid
        low = ask_low_next(w["snaps"].get(left - 60), side)
        if low is not None and low <= px + 1e-9:
            return px, won
        continue                                          # not filled: try the next minute
    return None


def summarize(res):
    if not res:
        return None
    pnl = [(1.0 if won else 0.0) - px for px, won in res]
    n = len(pnl)
    mu = statistics.mean(pnl)
    se = statistics.pstdev(pnl) / math.sqrt(n) if n > 1 else 0
    return {"n": n, "win": sum(1 for _, w in res if w) / n, "px": statistics.mean(p for p, _ in res),
            "edge": mu * 100, "se": se * 100, "worst_streak": worst_streak(pnl)}


def worst_streak(pnl):
    best = cur = 0
    for x in pnl:
        cur = cur + 1 if x < 0 else 0
        best = max(best, cur)
    return best


BANDS = [(0.80, 0.90), (0.85, 0.95), (0.88, 0.92), (0.87, 0.93), (0.90, 0.95), (0.90, 0.97),
         (0.85, 0.92), (0.92, 0.97), (0.93, 0.98), (0.95, 0.99), (0.75, 0.85), (0.70, 0.80)]
STARTS = [60, 120, 180, 240, 300]                       # seconds left when the entry window opens
ENDS = [60, 120]                                        # last snapshot used (seconds left)
STYLES = ["taker", "maker"]


def main():
    data = {c: load(c) for c in COINS}
    for c in COINS:
        d = data[c]
        print(f"{c}: {len(d)} windows, {dt.datetime.utcfromtimestamp(d[0]['t']):%b %d} -> "
              f"{dt.datetime.utcfromtimestamp(d[-1]['t']):%b %d}, median contracts/window {statistics.median(w['vol'] for w in d):.0f}")
    print()
    rows = []
    for (lo, hi), st, en, sty in itertools.product(BANDS, STARTS, ENDS, STYLES):
        if en > st:
            continue
        r = {"band": f"{lo * 100:.0f}-{hi * 100:.0f}", "start": st, "end": en, "style": sty}
        for c in COINS:
            d = data[c]
            k = len(d) * 2 // 3
            tr, te = d[:k], d[k:]
            a = [x for x in (trade(w, lo, hi, st, en, sty) for w in tr) if x]
            b = [x for x in (trade(w, lo, hi, st, en, sty) for w in te) if x]
            r[c] = (summarize(a), summarize(b), summarize(a + b))
        rows.append(r)

    def score(r):                                       # worst coin's older-2/3 edge, needs volume
        vals = []
        for c in COINS:
            s = r[c][0]
            if not s or s["n"] < 150:
                return -99
            vals.append(s["edge"] - s["se"])
        return min(vals)

    rows.sort(key=score, reverse=True)
    print("Top settings by the weakest coin on the older 2/3 (edge minus 1 std error), then the newest 1/3:")
    print(f"{'band':>7} {'start':>5} {'end':>4} {'style':>6} | " +
          " | ".join(f"{c}: old n  edge±se  | new n  edge±se " for c in COINS))
    for r in rows[:25]:
        line = f"{r['band']:>7} {r['start']:>5} {r['end']:>4} {r['style']:>6} | "
        parts = []
        for c in COINS:
            a, b, _ = r[c]
            fa = f"{a['n']:>4} {a['edge']:+5.1f}±{a['se']:.1f}" if a else "   –          "
            fb = f"{b['n']:>4} {b['edge']:+5.1f}±{b['se']:.1f}" if b else "   –          "
            parts.append(f"{fa} | {fb}")
        print(line + " || ".join(parts))

    # The user's idea, as asked: ~90c favorites in the last few minutes
    print("\nThe '~90c in the last few minutes' family (all windows):")
    for (lo, hi) in [(0.85, 0.95), (0.88, 0.92), (0.87, 0.93), (0.90, 0.95)]:
        for st in (120, 180, 240, 300):
            for sty in STYLES:
                r = next(x for x in rows if x["band"] == f"{lo * 100:.0f}-{hi * 100:.0f}" and x["start"] == st
                         and x["end"] == 60 and x["style"] == sty)
                print(f"  {r['band']} from {st // 60} min left, {sty:>5}: " + "  ".join(
                    f"{c} n={r[c][2]['n']} win {r[c][2]['win'] * 100:.1f}% px {r[c][2]['px'] * 100:.1f}¢ edge {r[c][2]['edge']:+.1f}±{r[c][2]['se']:.1f}"
                    if r[c][2] else f"{c} –" for c in COINS))
    print("\nDoes the favorite's price move over the last minute matter? (all windows, maker / taker)")
    for (lo, hi, st) in [(0.95, 0.99, 300), (0.92, 0.97, 300), (0.85, 0.95, 300), (0.88, 0.92, 300), (0.85, 0.95, 180), (0.90, 0.95, 240)]:
        for tr in (None, "rise", "flat_or_rise", "fall"):
            line = f"  {lo*100:.0f}-{hi*100:.0f} from {st//60} min, {str(tr):>12}: "
            for sty in STYLES:
                for c in COINS:
                    d = data[c]
                    s_ = summarize([x for x in (trade(w, lo, hi, st, 60, sty, trend=tr) for w in d) if x])
                    line += f"{c}/{sty[0]} n={s_['n']:>4} {s_['edge']:+5.1f}±{s_['se']:.1f}  " if s_ else f"{c} –  "
            print(line)
    json.dump([{k: v for k, v in r.items()} for r in rows], open(os.path.join(D, "results.json"), "w"), default=str)


if __name__ == "__main__":
    main()
