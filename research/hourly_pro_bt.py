"""Backtest for the BTC Hourly Pro setup: model-vs-market on the KXBTCD ladder, tuned on the older 2/3, checked on the newest 1/3.
    python hourly_pro_bt.py
Entry = at M minutes left, for each listed strike compare model P(yes) with the quote; buy the side whose edge after fee is
largest and above a threshold; one buy per hour, held to settlement. Fills: 'ask' = pay the ask + taker fee (no luck needed);
'maker' = rest at the bid, count it filled only if the next minute's ask low reached it."""
import json, gzip, math, os, statistics, collections, sys
D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_hourly")
f = lambda x: float(x) if x not in (None, "") else None
fee = lambda p: 0.07 * p * (1 - p)
Phi = lambda z: 0.5 * (1 + math.erf(z / math.sqrt(2)))

def load():
    ev = collections.defaultdict(list)
    for l in open(os.path.join(D, "candles.jsonl")):
        r = json.loads(l); ev[r["event"]].append(r)
    # Coinbase keys are candle START times; the close is known one minute later -> shift so btc[t] = price known at t (no look-ahead)
    btc = {int(k) + 60: v for k, v in json.load(gzip.open(os.path.join(D, "btc.json.gz"), "rt")).items()}
    return ev, btc

def spot_at(btc, t):
    t -= t % 60
    for dt in range(0, 240, 60):
        if t - dt in btc: return btc[t - dt]
def vol(btc, t, win, lam=None):
    t -= t % 60
    pts = [btc[m] for m in range(t - win, t + 1, 60) if m in btc]
    if len(pts) < win // 60 * 0.7: return None
    r2 = [math.log(pts[i] / pts[i - 1]) ** 2 for i in range(1, len(pts))]
    if lam:
        w = [lam ** (len(r2) - 1 - i) for i in range(len(r2))]
        return math.sqrt(sum(a * b for a, b in zip(w, r2)) / sum(w) / 60)
    return math.sqrt(sum(r2) / len(r2) / 60)

def quote(cands, cut):
    c = None; nxt = None
    cs = sorted(cands, key=lambda c: c["end_period_ts"])
    for i, x in enumerate(cs):
        if x["end_period_ts"] <= cut: c = x; nxt = cs[i + 1] if i + 1 < len(cs) else None
        else: break
    if not c: return None
    b, a = f(c["yes_bid"].get("close_dollars")), f(c["yes_ask"].get("close_dollars"))
    if b is None or a is None: return None
    nl = f(nxt["yes_ask"].get("low_dollars")) if nxt else None
    nbh = f(nxt["yes_bid"].get("high_dollars")) if nxt else None
    return b, a, nl, nbh

def sigma(btc, t, kind):
    if kind == "w30": return vol(btc, t, 1800)
    if kind == "w60": return vol(btc, t, 3600)
    if kind == "ew": return vol(btc, t, 3600, 0.95)
    if kind == "mix":
        a, b = vol(btc, t, 1800), vol(btc, t, 6 * 3600)
        return math.sqrt(0.5 * a * a + 0.5 * b * b) if a and b else None

def pyes(spot, K, sig, tleft, k, tail):
    T = max(tleft - 40, 20)
    z = math.log(spot / K) / (sig * k * math.sqrt(T))
    if tail:   # fat-tail: shrink extreme z (student-t-ish via logistic-ish scaling)
        return 1 / (1 + math.exp(-1.702 * z / (1 + tail * abs(z) / 3)))
    return Phi(z)

def run(ev, btc, left, kind, k, tail, thr, fill, lo=0.0, hi=1.0, maxsp=0.04):
    out = []
    for name, strikes in sorted(ev.items(), key=lambda kv: kv[1][0]["close"]):
        cl = strikes[0]["close"]; cut = cl - left * 60
        spot = spot_at(btc, cut); sig = sigma(btc, cut, kind)
        if not spot or not sig: continue
        best = None
        for r in strikes:
            q = quote(r["candles"], cut)
            if not q: continue
            b, a, nl, nbh = q
            if a >= 1 or b <= 0 or a - b > maxsp: continue
            p = pyes(spot, r["strike"], sig, left * 60, k, tail)
            yes_win = r["result"] == "yes"
            for side in ("yes", "no"):
                ps = p if side == "yes" else 1 - p
                ask = a if side == "yes" else 1 - b
                bid = b if side == "yes" else 1 - a
                win = yes_win if side == "yes" else not yes_win
                if fill == "ask":
                    price = ask; cost = ask + fee(ask); filled = True
                else:
                    price = bid; cost = bid  # resting bid, no fee
                    filled = (nl is not None and (nl <= 1 - bid if side == "no" else nl <= bid)) if False else None
                    if side == "yes": filled = nl is not None and nl <= bid
                    else: filled = nbh is not None and nbh >= 1 - bid
                if not (lo <= price < hi): continue
                e = ps - (ask + fee(ask)) if fill == "ask" else ps - bid
                if e >= thr and (best is None or e > best[0]):
                    best = (e, cl, (1.0 if win else 0.0) - cost, filled, price, ps)
        if best: out.append(best)
    return out

def stat(name, rows, show=True):
    if not rows: print(f"{name:52s} none"); return None
    rows = [r for r in rows if r[3]]
    if not rows: print(f"{name:52s} no fills"); return None
    hrs = [r[1] for r in rows]; cut = sorted(set(hrs))[int(len(set(hrs)) * 2 / 3)]
    tr = [r[2] for r in rows if r[1] < cut]; te = [r[2] for r in rows if r[1] >= cut]
    m = lambda x: statistics.mean(x) * 100 if x else float("nan")
    se = statistics.pstdev([r[2] for r in rows]) / math.sqrt(len(rows)) * 100
    wr = statistics.mean(1 if r[2] > -0.5 and r[2] + r[4] > 0.5 else 0 for r in rows)
    print(f"{name:52s} n{len(rows):>4} all {m([r[2] for r in rows]):+6.2f}±{se:.2f}c | train {m(tr):+6.2f} (n{len(tr)}) test {m(te):+6.2f} (n{len(te)})")
    return m(tr), m(te), len(rows)

if __name__ == "__main__":
    ev, btc = load()
    print(len(ev), "hours,", len(btc), "btc minutes\n")
    for fill in ("ask", "maker"):
        print("=====", fill)
        for left in (15, 10, 7, 5, 3):
            for kind in ("w30", "ew", "mix"):
                for k in (1.0, 1.15):
                    for thr in (0.03, 0.06):
                        stat(f"{fill} L{left} {kind} k{k} thr{thr}", run(ev, btc, left, kind, k, 0, thr, fill))
