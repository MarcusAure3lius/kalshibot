"""Does the bot's BTC model know anything Kalshi's price doesn't?  Per-second, per window.

For each window and each 5s step:
  market: Kalshi YES bid/ask (last NO-taker / YES-taker print in the previous 5s), mid
  model : the bot's TWAP-aware probability from Kraken 1s prices, strike from Kalshi,
          basis learned at the open (strike - Kraken 60s avg before the open), EWMA vol.
Then: calibration / log-loss of market vs model, a logistic test of whether the model adds
information, and taker P&L after fees for "buy when model beats the ask by X".
"""
import os
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(os.path.join(DATA, "hist"), exist_ok=True)

import glob, gzip, json, math, sys
from datetime import datetime
import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bot.model import prob_up

def ts(s): return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()

kr = np.array(json.load(gzip.open(os.path.join(DATA, "kraken.json.gz"), "rt")))     # (time, price)
t0 = int(kr[0, 0]); secs = np.arange(t0, int(kr[-1, 0]) + 1)
idx = np.searchsorted(kr[:, 0], secs, side="right") - 1
px = kr[np.clip(idx, 0, None), 1]                                               # last price each second
lr = np.diff(np.log(px), prepend=np.log(px[0]))
alpha = 1 - 0.5 ** (1 / 900); var = np.empty_like(lr); v = (6e-5) ** 2
for i, r in enumerate(lr):
    v = (1 - alpha) * v + alpha * r * r; var[i] = v
sig = np.sqrt(var)
def P(t): return px[int(t) - t0]
def S(t): return sig[int(t) - t0]

rows = []
for fn in sorted(glob.glob(os.path.join(DATA, "hist", "KXBTC15M-*.json.gz"))):
    d = json.load(gzip.open(fn, "rt")); m = d["m"]
    if m["result"] not in ("yes", "no") or not m["floor_strike"]: continue
    o, c = ts(m["open_time"]), ts(m["close_time"]); y = 1 if m["result"] == "yes" else 0
    if o - 120 < t0 or c > secs[-1]: continue
    strike = float(m["floor_strike"])
    kr_open = px[int(o - 60) - t0:int(o) - t0].mean()
    basis = strike - kr_open                                         # learned at the open, as the bot does
    tr = np.array([(ts(t), p, s == "yes") for t, p, n, s in d["t"]], dtype=float)
    tr = tr[np.argsort(tr[:, 0])]
    for t in range(int(o) + 30, int(c) - 2, 5):
        lo = np.searchsorted(tr[:, 0], t - 5); hi = np.searchsorted(tr[:, 0], t)
        w = tr[lo:hi]
        if not len(w): continue
        asks = w[w[:, 2] > 0, 1]; bids = w[w[:, 2] == 0, 1]
        if not len(asks) or not len(bids): continue
        ask, bid = asks[-1], bids[-1]
        if ask - bid > .05 or ask <= bid: continue
        left = c - t
        L = 60
        x = math.log(P(t) / (strike - basis))
        obs = None
        if left < L:
            seg = px[int(c - L) - t0:int(t) - t0 + 1]
            obs = float(np.mean(np.log(seg / (strike - basis))))
        p_model = prob_up(x, left, S(t) * 1.15, L, obs)
        rows.append((m["ticker"], o, t - o, bid, ask, p_model, y))
df = pd.DataFrame(rows, columns=["ticker", "open", "t", "bid", "ask", "model", "y"])
df["mid"] = (df.bid + df.ask) / 2
df.to_pickle(os.path.join(DATA, "model_rows.pkl"))
print(f"windows {df.ticker.nunique()}  samples {len(df):,}")

def ll(p, y):
    p = np.clip(p, 1e-4, 1 - 1e-4); return -(y * np.log(p) + (1 - y) * np.log(1 - p)).mean()
print("\n=== Accuracy (lower log-loss = better) by minute block ===")
for lo, hi in [(0, 120), (120, 360), (360, 600), (600, 840), (840, 900), (0, 900)]:
    s = df[(df.t >= lo) & (df.t < hi)]
    print(f"t {lo:3d}-{hi:3d}s  n={len(s):6d}  market {ll(s.mid, s.y):.4f}  model {ll(s.model, s.y):.4f}  50/50 blend {ll((s.mid + s.model) / 2, s.y):.4f}")

# logistic: y ~ a + b*logit(mid) + c*logit(model)  (does model add info?)
from numpy.linalg import lstsq
def logit(p): p = np.clip(p, 1e-3, 1 - 1e-3); return np.log(p / (1 - p))
X = np.column_stack([np.ones(len(df)), logit(df.mid), logit(df.model)]); yv = df.y.values.astype(float)
w = np.zeros(3)
for _ in range(50):                                                   # IRLS
    z = X @ w; p = 1 / (1 + np.exp(-z)); Wt = p * (1 - p) + 1e-9
    w = w + np.linalg.solve(X.T @ (X * Wt[:, None]), X.T @ (yv - p))
print(f"\nLogistic weights: market {w[1]:.3f}, model {w[2]:.3f}  (model > 0 means it adds information)")
# window-bootstrap of model weight
tick = df.ticker.values; ut = np.unique(tick); rng = np.random.default_rng(0); ws = []
g = {k: np.where(tick == k)[0] for k in ut}
for _ in range(100):
    sel = np.concatenate([g[k] for k in rng.choice(ut, len(ut))]); Xb, yb = X[sel], yv[sel]; wb = np.zeros(3)
    for _ in range(25):
        p = 1 / (1 + np.exp(-(Xb @ wb))); Wt = p * (1 - p) + 1e-9; wb = wb + np.linalg.solve(Xb.T @ (Xb * Wt[:, None]), Xb.T @ (yb - p))
    ws.append(wb[2])
print(f"model weight 95% CI [{np.percentile(ws, 2.5):.3f}, {np.percentile(ws, 97.5):.3f}]")
