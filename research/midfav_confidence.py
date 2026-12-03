"""Does a "bot confidence" check make the mid favorite pick better trades?

python midfav_confidence.py   (after midfav_download.py and midfav_build.py)

Each row is a moment with 5 to 1 minutes left when one side's ask was 65-75¢. P&L is per
contract, buying at the ask and paying Kalshi's taker fee, held to settlement (and, in the
"with TP" column, closed at 98¢ when its bid reached 98¢ in a later minute).
"""
import math, os
import numpy as np, pandas as pd
import statsmodels.api as sm

D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_midfav")
df = pd.read_csv(os.path.join(D, "rows.csv.gz")).sort_values("t")
df["pnl"] = df.won - df.ask - df.fee
df["pnl_tp"] = np.where(df.tp == 1, 0.98 - df.ask - df.fee, df.pnl)
df["lgt"] = np.log(df.ask / (1 - df.ask))
cut = df.t.median()
df["half"] = np.where(df.t < cut, "older", "newer")
first = df.groupby("ticker", as_index=False).first()          # what midfav actually trades: first chance per window


def line(name, g):
    n = len(g)
    if n == 0:
        return f"{name:34s}    0"
    se = g.pnl.std(ddof=1) / math.sqrt(n) if n > 1 else float("nan")
    halves = " ".join(f"{h}:{g[g.half == h].pnl.mean() * 100:+5.1f}¢({(g.half == h).sum()})" for h in ("older", "newer"))
    return (f"{name:34s} {n:5d}  won {g.won.mean():5.1%}  avg ask {g.ask.mean() * 100:4.1f}¢  "
            f"P&L {g.pnl.mean() * 100:+5.1f}¢ ±{se * 100:3.1f}  with TP {g.pnl_tp.mean() * 100:+5.1f}¢  | {halves}")


print("=== Mid favorite as it is today (first chance per window) ===")
print(line("all", first))
for s, g in first.groupby("s"):
    print(line(f"  {s // 60} min left", g))

print("\n=== How well the bot's model is calibrated here (all rows) ===")
df["pbin"] = pd.cut(df.p_side, [0, .4, .55, .65, .75, .85, .95, 1])
print(df.groupby("pbin", observed=True).agg(n=("won", "size"), model=("p_side", "mean"),
                                            price=("ask", "mean"), won=("won", "mean")).round(3))

print("\n=== Does each reading add anything beyond Kalshi's price? (logistic regression, all rows) ===")
print("coef > 0 means a higher reading = more likely to win than the price alone says")
feats = {"edge": "model minus price", "z": "lead in std devs", "btc1": "BTC last 1 min, our way",
         "btc2": "BTC last 2 min, our way", "k1": "our price change last 1 min", "k2": "our price change last 2 min",
         "sig_bp": "volatility (bp/s)", "spread": "spread", "s": "seconds left"}
for f, desc in feats.items():
    d = df.dropna(subset=[f])
    X = sm.add_constant(d[["lgt", f]].astype(float))
    try:
        r = sm.Logit(d.won, X).fit(disp=0, cov_type="cluster", cov_kwds={"groups": pd.factorize(d.ticker)[0]})
        print(f"  {f:7s} {desc:28s} coef {r.params[f]:+7.3f}  p={r.pvalues[f]:.3f}  n={len(d)}")
    except Exception as e:
        print(f"  {f:7s} failed: {e}")

print("\n=== Trades kept by each possible confidence filter (first chance per window) ===")


def filt(name, mask):
    print(line(name, first[mask.fillna(False)]))


q = first
for thr in (-0.10, -0.05, 0.0, 0.05):
    filt(f"model edge >= {thr * 100:+.0f}¢", q.edge >= thr)
for thr in (0.25, 0.5, 0.75, 1.0):
    filt(f"z >= {thr}", q.z >= thr)
for thr in (0.0, 0.5):
    filt(f"BTC last 1 min our way >= {thr}", q.btc1 >= thr)
filt("BTC last 1 min against us", q.btc1 < 0)
filt("price rose into range (k1 > 0)", q.k1 > 0)
filt("price fell into range (k1 < 0)", q.k1 < 0)
filt("rose last 2 min (k2 > 0)", q.k2 > 0)
filt("fell last 2 min (k2 < 0)", q.k2 < 0)
filt("quiet market (< 0.5 bp/s)", q.sig_bp < 0.5)
filt("normal (0.5-1.0 bp/s)", (q.sig_bp >= 0.5) & (q.sig_bp < 1.0))
filt("wild (>= 1.0 bp/s)", q.sig_bp >= 1.0)
filt("ask 65-69¢", q.ask < 0.695)
filt("ask 70-75¢", q.ask >= 0.695)

print("\n=== Out of sample: pick the filter on the older half, test it on the newer half ===")
old, new = first[first.half == "older"], first[first.half == "newer"]
cands = []
for f in ("edge", "z", "btc1", "btc2", "k1", "k2"):
    for qt in (0.2, 0.33, 0.5):
        thr = old[f].quantile(qt)
        for direction in (1, -1):
            keep = (old[f] * direction) >= thr * direction
            if keep.sum() >= 40:
                cands.append((old[keep].pnl.mean(), f, direction, thr, keep.sum()))
cands.sort(reverse=True)
for pnl_old, f, direction, thr, n_old in cands[:6]:
    keep = (new[f] * direction) >= thr * direction
    g = new[keep.fillna(False)]
    print(f"  {f:5s} {'>=' if direction > 0 else '<='} {thr:+.3f}: older {pnl_old * 100:+5.1f}¢ ({n_old})  ->  "
          f"newer {g.pnl.mean() * 100:+5.1f}¢ ({len(g)})   newer without filter {new.pnl.mean() * 100:+5.1f}¢")
