"""Edge analysis, memory-light: aggregate per (window, bucket) first, bootstrap over windows."""
import os
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(os.path.join(DATA, "hist"), exist_ok=True)

import glob, gzip, json, sys
from datetime import datetime
import numpy as np
import pandas as pd

def ts(s): return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
PB = [0, .05, .1, .2, .3, .4, .5, .6, .7, .8, .9, .95, 1.0001]
agg = []          # one row per (window, minute, maker-price bucket, yes-price bucket, taker side)
W = []
for fn in sorted(glob.glob(os.path.join(DATA, "hist", "KXBTC15M-*.json.gz"))):
    d = json.load(gzip.open(fn, "rt")); m = d["m"]
    if m["result"] not in ("yes", "no") or not d["t"]: continue
    o, y = ts(m["open_time"]), 1.0 if m["result"] == "yes" else 0.0
    W.append(dict(ticker=m["ticker"], open=o, y=y, strike=float(m["floor_strike"] or 0), final=float(m["expiration_value"] or 0)))
    a = np.array([(ts(t) - o, p, n, s == "yes") for t, p, n, s in d["t"]], dtype=float)
    t, p, n, ty = a[:, 0], a[:, 1], a[:, 2], a[:, 3] > 0
    ok = (t >= 0) & (t <= 900); t, p, n, ty = t[ok], p[ok], n[ok], ty[ok]
    maker = np.where(ty, p - y, y - p); mpx = np.where(ty, 1 - p, p)
    fee = 0.07 * p * (1 - p)
    f = pd.DataFrame(dict(minute=np.clip(t // 60, 0, 14).astype(int), mpb=np.digitize(mpx, PB) - 1, ypb=np.digitize(p, PB) - 1,
                          ty=ty, n=n, mk=maker * n, fee=fee * n, pn=p * n, yn=y * n))
    g = f.groupby(["minute", "mpb", "ypb", "ty"]).sum().reset_index(); g["ticker"] = m["ticker"]; g["open"] = o
    agg.append(g)
A = pd.concat(agg, ignore_index=True); W = pd.DataFrame(W).sort_values("open").reset_index(drop=True)
A.to_pickle(os.path.join(DATA, "agg.pkl")); W.to_pickle(os.path.join(DATA, "windows.pkl"))
print(f"windows {len(W)}  ({datetime.utcfromtimestamp(W.open.min()):%m-%d %H:%M} to {datetime.utcfromtimestamp(W.open.max()):%m-%d %H:%M} UTC)  contracts {A.n.sum():,.0f}  Up won {W.y.mean():.1%}")

rng = np.random.default_rng(1)
def summarize(sub, col="mk", B=500):
    per = sub.groupby("ticker")[[col, "n"]].sum()
    if len(per) < 10: return [len(per), per.n.sum(), np.nan, np.nan, np.nan]
    s, n = per[col].values, per.n.values; k = rng.integers(0, len(per), (B, len(per)))
    boots = s[k].sum(1) / n[k].sum(1)
    return [len(per), n.sum(), s.sum() / n.sum() * 100, np.percentile(boots, 2.5) * 100, np.percentile(boots, 97.5) * 100]
lab = lambda i: f"{PB[i]*100:.0f}-{min(PB[i+1],1)*100:.0f}¢"
def show(rows, cols): print(pd.DataFrame(rows, columns=cols).to_string(index=False, float_format=lambda v: f"{v:,.2f}")); print()

if __name__ == "__main__":
    A["tk"] = -A.mk - A.fee
    print("\n=== 1. Overall ¢/contract ===")
    for c in ("mk", "tk"):
        r = summarize(A, c); print(f"{'maker' if c=='mk' else 'taker'} {r[2]:+.2f}¢ [{r[3]:+.2f}, {r[4]:+.2f}]")
    print("\n=== 2. Maker edge by price the maker paid ===")
    show([[lab(b)] + summarize(A[A.mpb == b]) for b in sorted(A.mpb.unique())], ["maker paid", "windows", "contracts", "¢/ct", "lo95", "hi95"])
    print("=== 3. Maker edge by minute ===")
    show([[m] + summarize(A[A.minute == m]) for m in range(15)], ["minute", "windows", "contracts", "¢/ct", "lo95", "hi95"])
    print("=== 4. Calibration (YES price bucket -> YES win rate) ===")
    rows = []
    for b in sorted(A.ypb.unique()):
        s = A[A.ypb == b]; per = s.groupby("ticker")[["yn", "pn", "n"]].sum()
        rows.append([lab(b), len(per), per.pn.sum() / per.n.sum(), per.yn.sum() / per.n.sum()])
    show(rows, ["YES price", "windows", "avg price", "YES won"])
    print("=== 5. Maker ¢/ct: time block x maker-paid (>=30 windows) ===")
    TB = [(0, 1), (1, 3), (3, 6), (6, 10), (10, 14), (14, 15)]
    PG = [(0, 2), (2, 4), (4, 6), (6, 8), (8, 10), (10, 12)]
    rows = []
    for lo, hi in TB:
        r = [f"min {lo}-{hi}"]
        for a, b in PG:
            s = A[(A.minute >= lo) & (A.minute < hi) & (A.mpb >= a) & (A.mpb < b)]
            x = summarize(s); r.append(x[2] if x[0] >= 30 else np.nan)
        rows.append(r)
    show(rows, ["time"] + [f"{PB[a]*100:.0f}-{min(PB[b],1)*100:.0f}¢" for a, b in PG])
    print("=== 6. Stability: maker paid 60-90¢ vs 10-40¢, minutes 2-13, by day ===")
    A["day"] = pd.to_datetime(A.open, unit="s").dt.strftime("%m-%d")
    rows = []
    for day, s in A[(A.minute >= 2) & (A.minute < 14)].groupby("day"):
        fav = summarize(s[(s.mpb >= 6) & (s.mpb < 9)]); dog = summarize(s[(s.mpb >= 2) & (s.mpb < 5)])
        rows.append([day, fav[0], fav[2], fav[3], fav[4], dog[2]])
    show(rows, ["day", "windows", "fav ¢/ct", "lo", "hi", "underdog ¢/ct"])
